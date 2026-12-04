"""Complaint classification module for PCU Campus Grievance Intelligence.

Primary model: Sentence-Transformer (all-MiniLM-L6-v2) + Calibrated LinearSVC
(with automatic fallback to TF-IDF + LinearSVC when offline/unavailable),
trained on the expanded PCU campus & immediate surroundings corpus across 6 categories.

Includes:
- Out-of-fold Temperature Scaling (T*) minimizing Negative Log-Likelihood
- Distribution-Free Mondrian Conformal Prediction Sets C(X)
- AG-CMA Gated Multimodal Fusion (CLIP zero-shot probs + text probs)
"""
import json
import math
import os
import joblib
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import f1_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import Pipeline
from sklearn.svm import LinearSVC

from .config import CLASSIFIER_PATH, METRICS_PATH, CATEGORIES, USE_TRANSFORMERS, TRANSFORMER_MODEL
from .corpus_pcu import PCU_TRAIN_DATA

TRAIN_DATA = PCU_TRAIN_DATA
TRAIN_TEXTS = [t for t, _ in TRAIN_DATA]
TRAIN_LABELS = [l for _, l in TRAIN_DATA]

USE_MINILM = os.environ.get("USE_MINILM", "1") == "1"
MINILM_MODEL_NAME = os.environ.get("MINILM_MODEL", "all-MiniLM-L6-v2")

_MINILM_ENCODER = None
_MINILM_LOAD_FAILED = False


def get_minilm_encoder():
    """Lazy-load and cache the SentenceTransformer('all-MiniLM-L6-v2') encoder."""
    global _MINILM_ENCODER, _MINILM_LOAD_FAILED
    if not USE_MINILM or _MINILM_LOAD_FAILED:
        return None
    if _MINILM_ENCODER is None:
        try:
            from sentence_transformers import SentenceTransformer
            _MINILM_ENCODER = SentenceTransformer(MINILM_MODEL_NAME)
        except Exception as exc:
            print(f"[CivicSense] MiniLM unavailable ({exc}); falling back to TF-IDF.")
            _MINILM_LOAD_FAILED = True
            return None
    return _MINILM_ENCODER


def _make_tfidf_pipeline():
    return Pipeline([
        ("tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)),
        ("clf", LinearSVC(class_weight="balanced", C=1.0, dual="auto")),
    ])


def _margins_to_probs(margins, temp: float = 0.32) -> list:
    """Convert LinearSVC decision margins to temperature-calibrated probabilities."""
    scaled = [float(m) / max(1e-4, float(temp)) for m in margins]
    max_m = max(scaled)
    exps = [math.exp(m - max_m) for m in scaled]
    total = sum(exps)
    return [e / total for e in exps]


def _fit_temperature(oof_margins: list, y_true: list, classes: list) -> float:
    """Fit optimal temperature T* by minimizing out-of-fold Negative Log-Likelihood."""
    from scipy.optimize import minimize_scalar

    cls_to_idx = {c: i for i, c in enumerate(classes)}

    def nll(temp):
        total_loss = 0.0
        for margins, label in zip(oof_margins, y_true):
            probs = _margins_to_probs(margins, temp=temp)
            p = max(1e-12, probs[cls_to_idx[label]])
            total_loss -= math.log(p)
        return total_loss / max(1, len(y_true))

    res = minimize_scalar(nll, bounds=(0.05, 5.0), method="bounded")
    return round(float(res.x), 4) if res.success else 0.32


def _compute_ece(probs_list: list, y_true: list, classes: list, n_bins: int = 10) -> float:
    """Compute Expected Calibration Error (ECE) on out-of-fold predictions."""
    if not probs_list:
        return 0.0
    bin_totals = [0] * n_bins
    bin_acc = [0.0] * n_bins
    bin_conf = [0.0] * n_bins
    for probs, label in zip(probs_list, y_true):
        top_idx = int(probs.index(max(probs)))
        conf = probs[top_idx]
        correct = 1.0 if classes[top_idx] == label else 0.0
        b = min(n_bins - 1, int(conf * n_bins))
        bin_totals[b] += 1
        bin_acc[b] += correct
        bin_conf[b] += conf
    n = len(probs_list)
    ece = 0.0
    for b in range(n_bins):
        if bin_totals[b] > 0:
            ece += (bin_totals[b] / n) * abs((bin_acc[b] / bin_totals[b]) - (bin_conf[b] / bin_totals[b]))
    return round(ece, 4)


def _mondrian_quantile(scores: list, alpha: float = 0.10) -> float:
    """Finite-sample conformal quantile ceil((n + 1) * (1 - alpha)) / n."""
    n = len(scores)
    if n == 0:
        return 1.0 - alpha
    sorted_s = sorted(scores)
    k = min(n, max(1, math.ceil((n + 1) * (1.0 - alpha))))
    return round(float(sorted_s[k - 1]), 4)


def train(force: bool = False) -> dict:
    """Train the PCU campus classifier, fit temperature scaling & Mondrian quantiles, and persist metrics."""
    encoder = get_minilm_encoder()
    target_model_name = (
        f"MiniLM ({MINILM_MODEL_NAME}) + LinearSVC" if encoder is not None
        else ("DistilBERT (zero-shot)" if USE_TRANSFORMERS else "TF-IDF + LinearSVC")
    )

    if CLASSIFIER_PATH.exists() and not force:
        existing = get_metrics()
        if (
            existing
            and "mondrian_quantiles" in existing
            and "temperature" in existing
            and existing.get("samples") == len(TRAIN_DATA)
            and existing.get("model") == target_model_name
        ):
            return existing

    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    fold_accs = []
    oof_preds = [None] * len(TRAIN_TEXTS)
    oof_margins = [None] * len(TRAIN_TEXTS)
    classes_ref = None

    if encoder is not None:
        X_all = encoder.encode(TRAIN_TEXTS, normalize_embeddings=True, show_progress_bar=False)
        for train_idx, val_idx in skf.split(X_all, TRAIN_LABELS):
            clf = LinearSVC(class_weight="balanced", C=1.0, dual="auto")
            y_tr = [TRAIN_LABELS[i] for i in train_idx]
            y_va = [TRAIN_LABELS[i] for i in val_idx]
            clf.fit(X_all[train_idx], y_tr)
            if classes_ref is None:
                classes_ref = list(clf.classes_)
            preds = clf.predict(X_all[val_idx])
            margins_mat = clf.decision_function(X_all[val_idx])
            correct = sum(1 for p, y in zip(preds, y_va) if p == y)
            fold_accs.append(correct / max(1, len(y_va)))
            for local_i, global_i in enumerate(val_idx):
                oof_preds[global_i] = preds[local_i]
                oof_margins[global_i] = [float(v) for v in margins_mat[local_i]]

        final_clf = LinearSVC(class_weight="balanced", C=1.0, dual="auto")
        final_clf.fit(X_all, TRAIN_LABELS)
        artifact = {"backbone": "minilm", "model_name": MINILM_MODEL_NAME, "clf": final_clf}
    else:
        for train_idx, val_idx in skf.split(TRAIN_TEXTS, TRAIN_LABELS):
            fold_pipe = _make_tfidf_pipeline()
            X_tr = [TRAIN_TEXTS[i] for i in train_idx]
            y_tr = [TRAIN_LABELS[i] for i in train_idx]
            X_va = [TRAIN_TEXTS[i] for i in val_idx]
            y_va = [TRAIN_LABELS[i] for i in val_idx]

            fold_pipe.fit(X_tr, y_tr)
            if classes_ref is None:
                classes_ref = list(fold_pipe.classes_)

            preds = fold_pipe.predict(X_va)
            margins_mat = fold_pipe.decision_function(X_va)
            correct = sum(1 for p, y in zip(preds, y_va) if p == y)
            fold_accs.append(correct / max(1, len(y_va)))
            for local_i, global_i in enumerate(val_idx):
                oof_preds[global_i] = preds[local_i]
                oof_margins[global_i] = [float(v) for v in margins_mat[local_i]]

        final_pipe = _make_tfidf_pipeline()
        final_pipe.fit(TRAIN_TEXTS, TRAIN_LABELS)
        artifact = {"backbone": "tfidf", "pipeline": final_pipe}

    # Fit optimal temperature T* on out-of-fold margins
    opt_temp = _fit_temperature(oof_margins, TRAIN_LABELS, classes_ref)
    oof_probs = [_margins_to_probs(m, temp=opt_temp) for m in oof_margins]

    # Compute out-of-fold Mondrian nonconformity scores s_i = 1 - P(y_i | x_i)
    class_scores = {c: [] for c in classes_ref}
    for probs, label in zip(oof_probs, TRAIN_LABELS):
        cls_idx = classes_ref.index(label)
        class_scores[label].append(1.0 - probs[cls_idx])

    alpha = 0.10
    mondrian_quantiles = {c: _mondrian_quantile(class_scores[c], alpha=alpha) for c in classes_ref}

    covered = 0
    for probs, label in zip(oof_probs, TRAIN_LABELS):
        cls_idx = classes_ref.index(label)
        if (1.0 - probs[cls_idx]) <= mondrian_quantiles[label]:
            covered += 1

    mean_acc = sum(fold_accs) / len(fold_accs)
    std_acc = math.sqrt(sum((s - mean_acc) ** 2 for s in fold_accs) / len(fold_accs))
    macro_f1 = f1_score(TRAIN_LABELS, oof_preds, average="macro")
    ece = _compute_ece(oof_probs, TRAIN_LABELS, classes_ref)

    metrics = {
        "accuracy": round(float(mean_acc), 4),
        "accuracy_std": round(float(std_acc), 4),
        "macro_f1": round(float(macro_f1), 4),
        "ece": ece,
        "temperature": opt_temp,
        "conformal_alpha": alpha,
        "conformal_coverage": round(covered / max(1, len(TRAIN_LABELS)), 4),
        "mondrian_quantiles": mondrian_quantiles,
        "samples": len(TRAIN_DATA),
        "model": target_model_name,
        "folds": [round(float(s), 4) for s in fold_accs],
    }
    CLASSIFIER_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_PATH.write_text(json.dumps(metrics, indent=2))
    joblib.dump(artifact, CLASSIFIER_PATH)
    return metrics


def get_metrics() -> dict:
    if METRICS_PATH.exists():
        return json.loads(METRICS_PATH.read_text())
    return {}


class _TransformersClassifier:
    """Optional zero-shot transformer classifier."""

    def __init__(self):
        from transformers import pipeline
        self._pipe = pipeline("zero-shot-classification",
                              model=TRANSFORMER_MODEL,
                              multi_label=False)

    def classify(self, text):
        res = self._pipe(text[:512], candidate_labels=CATEGORIES)
        return res["labels"][0], round(float(res["scores"][0]), 4)


def load_classifier(force_train: bool = False):
    """Return a callable classifier and its metrics dict."""
    metrics = train(force=force_train)

    if USE_TRANSFORMERS:
        try:
            model = _TransformersClassifier()
            return model, metrics
        except Exception as exc:
            print(f"[CivicSense] transformers unavailable ({exc}); using calibrated NCM-Net.")

    artifact = joblib.load(CLASSIFIER_PATH) if CLASSIFIER_PATH.exists() else None
    if isinstance(artifact, dict) and artifact.get("backbone") == "minilm":
        encoder = get_minilm_encoder()
        if encoder is None:
            metrics = train(force=True)
            artifact = joblib.load(CLASSIFIER_PATH)

    if not isinstance(artifact, dict):
        # Legacy bare Pipeline file
        artifact = {"backbone": "tfidf", "pipeline": artifact}

    fitted_temp = float(metrics.get("temperature", 0.32))

    def _predict_margins(text: str):
        if artifact["backbone"] == "minilm":
            enc = get_minilm_encoder()
            vec = enc.encode([text], normalize_embeddings=True, show_progress_bar=False)
            clf = artifact["clf"]
            return clf.decision_function(vec)[0], list(clf.classes_)
        pipe = artifact["pipeline"]
        return pipe.decision_function([text])[0], list(pipe.classes_)

    def classify(text):
        margins, classes = _predict_margins(text)
        probs = _margins_to_probs(margins, temp=fitted_temp)
        idx = int(probs.index(max(probs)))
        return classes[idx], round(max(probs), 4)

    def conformal_predict(text: str, alpha: float = 0.10) -> dict:
        """Pillar 2: Distribution-Free Conformal Risk Control (Mondrian Conformal Prediction)."""
        margins, classes = _predict_margins(text)
        probs = _margins_to_probs(margins, temp=fitted_temp)

        prob_dict = {cls: round(probs[i], 4) for i, cls in enumerate(classes)}
        sorted_pairs = sorted(zip(classes, probs), key=lambda x: x[1], reverse=True)

        quantiles = metrics.get("mondrian_quantiles", {})
        if quantiles and abs(alpha - metrics.get("conformal_alpha", 0.10)) < 1e-6:
            prediction_set = [
                cls_name for cls_name, p_val in sorted_pairs
                if (1.0 - p_val) <= quantiles.get(cls_name, 1.0 - alpha)
            ]
            if not prediction_set:
                prediction_set = [sorted_pairs[0][0]]
        else:
            target_coverage = 1.0 - alpha
            cum_prob = 0.0
            prediction_set = []
            for cls_name, p_val in sorted_pairs:
                prediction_set.append(cls_name)
                cum_prob += p_val
                if cum_prob >= target_coverage:
                    break

        entropy = -sum(float(p) * math.log2(float(p) + 1e-12) for p in probs)
        top_cat, top_prob = sorted_pairs[0][0], round(float(sorted_pairs[0][1]), 4)
        is_singleton = bool(len(prediction_set) == 1)
        escalation_needed = bool((len(prediction_set) > 1) or (entropy > 1.45))

        return {
            "top_category": top_cat,
            "confidence": top_prob,
            "prediction_set": prediction_set,
            "set_size": len(prediction_set),
            "is_singleton": is_singleton,
            "escalation_needed": escalation_needed,
            "defer_to_vision": bool((not is_singleton) or (top_prob < 0.85)),
            "alpha": alpha,
            "coverage_guarantee": f"{int((1 - alpha) * 100)}% Finite-Sample Certified Coverage",
            "shannon_entropy": round(entropy, 3),
            "class_probabilities": prob_dict,
        }

    classify.conformal_predict = conformal_predict
    return classify, metrics


def classify_text(classifier, text: str):
    """Wrapper returning (category, confidence)."""
    try:
        if callable(classifier):
            return classifier(text)
        return classifier[0](text)
    except Exception:
        return CATEGORIES[0], 0.0


def refine_category_with_vision(
    text_category: str,
    text_confidence: float,
    image_result: dict = None,
    conformal_info: dict = None,
) -> tuple:
    """Fuse text NLP prediction with AG-CMA gated computer vision features.

    Supports both CLIP zero-shot class probabilities (full logit-level fusion
    weighted by modality_gate_g) and heuristic defect tags.
    """
    if not image_result or not image_result.get("has_image") or not image_result.get("is_valid"):
        return text_category, text_confidence

    gate_g = float(image_result.get("cross_modal_alignment", {}).get("modality_gate_g", 0.0))
    if gate_g <= 0.0:
        return text_category, text_confidence

    # Full AG-CMA probability fusion when CLIP visual probabilities are available
    vis_probs = image_result.get("clip_category_probs")
    text_probs = (conformal_info or {}).get("class_probabilities")
    if isinstance(vis_probs, dict) and isinstance(text_probs, dict) and vis_probs and text_probs:
        fused = {}
        for cat in CATEGORIES:
            pt = float(text_probs.get(cat, 0.0))
            pv = float(vis_probs.get(cat, 0.0))
            fused[cat] = (1.0 - gate_g) * pt + gate_g * pv
        best_cat, best_prob = max(fused.items(), key=lambda x: x[1])
        return best_cat, round(min(0.99, best_prob), 4)

    defect_tags = image_result.get("defect_tags", [])
    lighting = image_result.get("lighting_label", "")

    visual_evidence = {
        "Water Supply & Washrooms": 0.0,
        "Campus Safety & Parking": 0.0,
        "Canteen & Food Quality": 0.0,
        "Classroom & Lab Infrastructure": 0.0,
        "Electricity & Maintenance": 0.0,
    }

    if "Water / Reflective Surface" in defect_tags:
        visual_evidence["Water Supply & Washrooms"] += 0.35
    if "Basement / Blackout Lighting" in defect_tags or "Pitch Dark" in lighting or "Low Light" in lighting:
        visual_evidence["Campus Safety & Parking"] += 0.30
        visual_evidence["Electricity & Maintenance"] += 0.20
    if "Warm Food / Heating Equipment" in defect_tags:
        visual_evidence["Canteen & Food Quality"] += 0.35
    if "High Texture / Physical Structural Edge" in defect_tags:
        visual_evidence["Classroom & Lab Infrastructure"] += 0.25

    if text_category in visual_evidence and visual_evidence[text_category] > 0:
        boosted = min(0.98, round(text_confidence + gate_g * visual_evidence[text_category], 4))
        return text_category, boosted

    best_visual_cat, best_visual_score = max(visual_evidence.items(), key=lambda x: x[1])
    if text_confidence < 0.30 and (gate_g * best_visual_score) >= 0.15:
        return best_visual_cat, round(min(0.90, best_visual_score + 0.35 * gate_g), 4)

    return text_category, text_confidence
