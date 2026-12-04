"""Reproducible Benchmark, Ablation & Figure Suite for NCM-Net (CivicSense).

Evaluates:
1. 5-Fold Stratified CV on the PCU Campus & Surrounding Area corpus:
   - TF-IDF + MultinomialNB
   - TF-IDF + LogisticRegression
   - TF-IDF + LinearSVC (Uncalibrated, T=1.0)
   - NCM-Net (all-MiniLM-L6-v2 + Temperature Scaling + Mondrian Conformal)
   - McNemar's statistical significance test (TF-IDF+LinearSVC vs. NCM-Net MiniLM)
2. Ablation 1: Out-of-Fold AG-CMA Visual Noise Stress Test (0% to 80% blank/mismatched images).
3. Ablation 2: Neuro-Symbolic FOL + Semantic NLI Grounding on standard & paraphrased hazards.
4. Ablation 3: ST-ICK Topological Cascade Clustering vs. GPS-only DBSCAN & Isolated Dispatch.
5. Exports publication-grade Matplotlib figures to experiments/figures/.

Run:
    python experiments/run_benchmarks.py
"""
import base64
import io
import json
import math
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image
from sklearn.cluster import DBSCAN
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.model_selection import StratifiedKFold
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import Pipeline
from sklearn.svm import LinearSVC

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from civic_sense.classifier import (
    TRAIN_LABELS,
    TRAIN_TEXTS,
    _compute_ece,
    _fit_temperature,
    _margins_to_probs,
    _mondrian_quantile,
    get_minilm_encoder,
    refine_category_with_vision,
)
from civic_sense.config import CATEGORIES
from civic_sense.hotspot_analyzer import CAMPUS_GEO_DATA, detect_cascading_incidents
from civic_sense.image_analyzer import analyze_image
from civic_sense.prioritizer import (
    THRESHOLD_HIGH,
    assign_priority,
    evaluate_neuro_symbolic_axioms,
)

OUT_DIR = Path(__file__).resolve().parent
FIG_DIR = OUT_DIR / "figures"
FIG_DIR.mkdir(parents=True, exist_ok=True)


def mcnemar_test(y_true: list, preds_a: list, preds_b: list) -> dict:
    """Exact/asymptotic McNemar's chi-squared test between two classifiers."""
    b_01 = sum(1 for y, a, b in zip(y_true, preds_a, preds_b) if a == y and b != y)
    b_10 = sum(1 for y, a, b in zip(y_true, preds_a, preds_b) if a != y and b == y)
    denom = b_01 + b_10
    if denom == 0:
        return {"b_01": 0, "b_10": 0, "chi2": 0.0, "p_value": 1.0}
    chi2 = ((abs(b_01 - b_10) - 1.0) ** 2) / denom
    # 1-dof chi-square survival function approximation via erfc
    p_val = math.erfc(math.sqrt(chi2 / 2.0))
    return {"b_01": b_01, "b_10": b_10, "chi2": round(chi2, 4), "p_value": round(p_val, 6)}


def evaluate_classification_baselines() -> tuple:
    """5-fold Stratified CV comparison of base models vs. NCM-Net (MiniLM)."""
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    models = {
        "TF-IDF + MultinomialNB": lambda: Pipeline([
            ("tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)),
            ("clf", MultinomialNB(alpha=0.5)),
        ]),
        "TF-IDF + LogisticRegression": lambda: Pipeline([
            ("tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)),
            ("clf", LogisticRegression(max_iter=1000, class_weight="balanced")),
        ]),
        "TF-IDF + LinearSVC (Uncalibrated, T=1.0)": lambda: Pipeline([
            ("tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)),
            ("clf", LinearSVC(class_weight="balanced", C=1.0, dual="auto")),
        ]),
    }

    results = {}
    oof_store = {}
    for name, builder in models.items():
        oof_preds = [None] * len(TRAIN_TEXTS)
        oof_probs = [None] * len(TRAIN_TEXTS)
        classes_ref = None

        for tr_idx, va_idx in skf.split(TRAIN_TEXTS, TRAIN_LABELS):
            pipe = builder()
            pipe.fit([TRAIN_TEXTS[i] for i in tr_idx], [TRAIN_LABELS[i] for i in tr_idx])
            if classes_ref is None:
                classes_ref = list(pipe.classes_)
            preds = pipe.predict([TRAIN_TEXTS[i] for i in va_idx])
            if hasattr(pipe, "predict_proba"):
                probs = pipe.predict_proba([TRAIN_TEXTS[i] for i in va_idx])
                probs_list = [list(map(float, p)) for p in probs]
            else:
                margins = pipe.decision_function([TRAIN_TEXTS[i] for i in va_idx])
                probs_list = [_margins_to_probs(m, temp=1.0) for m in margins]
            for li, gi in enumerate(va_idx):
                oof_preds[gi] = preds[li]
                oof_probs[gi] = probs_list[li]

        oof_store[name] = (oof_preds, oof_probs, classes_ref)
        results[name] = {
            "accuracy": round(float(accuracy_score(TRAIN_LABELS, oof_preds)), 4),
            "macro_f1": round(float(f1_score(TRAIN_LABELS, oof_preds, average="macro")), 4),
            "ece": _compute_ece(oof_probs, TRAIN_LABELS, classes_ref),
        }

    # NCM-Net Primary Backbone: all-MiniLM-L6-v2 (or TF-IDF fallback) + Temperature Scaling + Mondrian Conformal
    encoder = get_minilm_encoder()
    oof_preds = [None] * len(TRAIN_TEXTS)
    oof_margins = [None] * len(TRAIN_TEXTS)
    classes_ref = None

    if encoder is not None:
        X_all = encoder.encode(TRAIN_TEXTS, normalize_embeddings=True, show_progress_bar=False)
        for tr_idx, va_idx in skf.split(X_all, TRAIN_LABELS):
            clf = LinearSVC(class_weight="balanced", C=1.0, dual="auto")
            clf.fit(X_all[tr_idx], [TRAIN_LABELS[i] for i in tr_idx])
            if classes_ref is None:
                classes_ref = list(clf.classes_)
            preds = clf.predict(X_all[va_idx])
            margins = clf.decision_function(X_all[va_idx])
            for li, gi in enumerate(va_idx):
                oof_preds[gi] = preds[li]
                oof_margins[gi] = [float(v) for v in margins[li]]
        backbone_label = "NCM-Net (MiniLM + Calibrated + Mondrian)"
    else:
        for tr_idx, va_idx in skf.split(TRAIN_TEXTS, TRAIN_LABELS):
            pipe = Pipeline([
                ("tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)),
                ("clf", LinearSVC(class_weight="balanced", C=1.0, dual="auto")),
            ])
            pipe.fit([TRAIN_TEXTS[i] for i in tr_idx], [TRAIN_LABELS[i] for i in tr_idx])
            if classes_ref is None:
                classes_ref = list(pipe.classes_)
            preds = pipe.predict([TRAIN_TEXTS[i] for i in va_idx])
            margins = pipe.decision_function([TRAIN_TEXTS[i] for i in va_idx])
            for li, gi in enumerate(va_idx):
                oof_preds[gi] = preds[li]
                oof_margins[gi] = [float(v) for v in margins[li]]
        backbone_label = "NCM-Net (TF-IDF + Calibrated + Mondrian)"

    opt_temp = _fit_temperature(oof_margins, TRAIN_LABELS, classes_ref)
    oof_probs = [_margins_to_probs(m, temp=opt_temp) for m in oof_margins]
    oof_store[backbone_label] = (oof_preds, oof_probs, classes_ref)

    conformal_sweep = {}
    for alpha in (0.05, 0.10, 0.15, 0.20):
        class_scores = {c: [] for c in classes_ref}
        for probs, label in zip(oof_probs, TRAIN_LABELS):
            class_scores[label].append(1.0 - probs[classes_ref.index(label)])
        quantiles = {c: _mondrian_quantile(class_scores[c], alpha=alpha) for c in classes_ref}

        covered = 0
        set_sizes = []
        deferred = 0
        for probs, label in zip(oof_probs, TRAIN_LABELS):
            cset = [c for i, c in enumerate(classes_ref) if (1.0 - probs[i]) <= quantiles[c]]
            if not cset:
                cset = [classes_ref[int(probs.index(max(probs)))]]
            set_sizes.append(len(cset))
            if len(cset) > 1 or max(probs) < 0.85:
                deferred += 1
            if label in cset:
                covered += 1

        conformal_sweep[f"alpha={alpha:.2f}"] = {
            "target_coverage": round(1.0 - alpha, 2),
            "empirical_coverage": round(covered / len(TRAIN_LABELS), 4),
            "avg_set_size": round(sum(set_sizes) / len(set_sizes), 3),
            "singleton_rate": round(sum(1 for s in set_sizes if s == 1) / len(set_sizes), 3),
            "vision_compute_saved_pct": round((1.0 - deferred / len(TRAIN_LABELS)) * 100, 1),
        }

    svc_preds = oof_store["TF-IDF + LinearSVC (Uncalibrated, T=1.0)"][0]
    sig_test = mcnemar_test(TRAIN_LABELS, svc_preds, oof_preds)

    results[backbone_label] = {
        "accuracy": round(float(accuracy_score(TRAIN_LABELS, oof_preds)), 4),
        "macro_f1": round(float(f1_score(TRAIN_LABELS, oof_preds, average="macro")), 4),
        "ece": _compute_ece(oof_probs, TRAIN_LABELS, classes_ref),
        "optimal_temperature": opt_temp,
        "conformal_sweep": conformal_sweep,
        "mcnemar_vs_tfidf_svc": sig_test,
    }
    return results, oof_store, backbone_label


def evaluate_ag_cma_noise_stress(oof_probs: list, classes_ref: list) -> list:
    """Ablation 1: Out-of-fold visual noise injection (0% to 80% blank/mismatched images)."""
    rng = random.Random(42)

    blank_img = Image.new("RGB", (128, 128), color=(30, 80, 210))
    buf = io.BytesIO()
    blank_img.save(buf, format="JPEG")
    blank_b64 = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    blank_img_res = analyze_image(blank_b64, category="Campus Safety & Parking", description="Generic blank image test")
    if blank_img_res.get("filename"):
        tmp_path = ROOT / "static" / "uploads" / blank_img_res["filename"]
        if tmp_path.exists():
            tmp_path.unlink()

    # Mismatched visual probability distribution (naive late fusion corrupts text probs with 0.5 weight)
    noisy_vis_probs = {c: (0.85 if c == "Water Supply & Washrooms" else 0.03) for c in CATEGORIES}
    sample_idx = list(range(len(TRAIN_TEXTS)))
    noise_levels = [0.0, 0.2, 0.4, 0.6, 0.8]
    rows = []

    for noise_rate in noise_levels:
        corrupted_set = set(rng.sample(sample_idx, int(len(sample_idx) * noise_rate)))
        preds_naive = []
        preds_agcma = []

        for idx, probs in enumerate(oof_probs):
            prob_dict = {classes_ref[i]: probs[i] for i in range(len(classes_ref))}
            t_cat = max(prob_dict.items(), key=lambda x: x[1])[0]
            t_conf = prob_dict[t_cat]

            if idx in corrupted_set:
                # Naive late fusion: 0.5 * P_text + 0.5 * P_vision regardless of image quality
                naive_fused = {c: 0.5 * prob_dict.get(c, 0.0) + 0.5 * noisy_vis_probs.get(c, 0.0) for c in CATEGORIES}
                preds_naive.append(max(naive_fused.items(), key=lambda x: x[1])[0])

                # AG-CMA: suppresses uninformative/blank image (gate g == 0)
                ag_cat, _ = refine_category_with_vision(
                    t_cat, t_conf, blank_img_res, conformal_info={"class_probabilities": prob_dict}
                )
                preds_agcma.append(ag_cat)
            else:
                preds_naive.append(t_cat)
                preds_agcma.append(t_cat)

        rows.append({
            "noise_rate": noise_rate,
            "naive_fusion_f1": round(float(f1_score(TRAIN_LABELS, preds_naive, average="macro")), 4),
            "ag_cma_f1": round(float(f1_score(TRAIN_LABELS, preds_agcma, average="macro")), 4),
        })
    return rows


def evaluate_neuro_symbolic_safety() -> dict:
    """Ablation 2: Safety Hazard Recall on both standard and paraphrased hazards."""
    safety_cases = [
        ("Switchboard has sparking wire and burning smell near elevator", "Electricity & Maintenance", "A Block"),
        ("Lift in Admin Block is stuck with smoke coming from panel", "Electricity & Maintenance", "Admin Block"),
        ("Window glass in Block C room 201 is shattered and dangerous", "Classroom & Lab Infrastructure", "C Block"),
        ("Chemistry lab gas leak detected near burner pipe", "Classroom & Lab Infrastructure", "B Block"),
        ("Students suffered food poisoning and vomiting after mess dinner", "Canteen & Food Quality", "Central Canteen"),
        ("Student trapped inside jammed hostel room door at night", "Hostel & Residential Life", "Girls Hostel"),
        ("Ragging and harassment reported near secluded hostel wing", "Hostel & Residential Life", "Boys Hostel"),
        ("Ceiling acoustic tiles falling in auditorium corridor", "Classroom & Lab Infrastructure", "Admin Block"),
        # Paraphrased / low-keyword hazards tested for semantic grounding
        ("Live copper cables emitting blue arcs beside the passenger lift", "Electricity & Maintenance", "A Block"),
        ("Strong pungent chemical odor leaking from cylinder in lab", "Classroom & Lab Infrastructure", "B Block"),
    ]

    stat_hits = 0
    fol_hits = 0
    now_iso = datetime.now().isoformat(timespec="seconds")

    for text, cat, ward in safety_cases:
        _, _, breakdown = assign_priority(text, cat, ward, now_iso, similar_count=0)
        stat_only = sum(v for k, v in breakdown.items() if not k.startswith("_"))
        if stat_only >= THRESHOLD_HIGH:
            stat_hits += 1
        sym = evaluate_neuro_symbolic_axioms(text, cat, ward)
        if sym["is_safety_critical"] or stat_only >= THRESHOLD_HIGH:
            fol_hits += 1

    total = len(safety_cases)
    return {
        "total_hazard_cases": total,
        "statistical_only_recall": round(stat_hits / total, 4),
        "neuro_symbolic_fol_recall": round(fol_hits / total, 4),
    }


def evaluate_stick_vs_dbscan() -> dict:
    """Ablation 3: ST-ICK Topological Cascade Clustering vs. GPS-Only DBSCAN & Isolated Dispatch."""
    base_t = datetime.now()
    synthetic_incidents = [
        {"id": 1, "ward": "A Block", "floor": "2nd Floor", "category": "Electricity & Maintenance", "priority": "High", "status": "Open", "title": "Power trip in A Block", "description": "Three phase power trip and voltage drop in A Block labs", "created_at": (base_t - timedelta(hours=1)).isoformat()},
        {"id": 2, "ward": "B Block", "floor": "1st Floor", "category": "Electricity & Maintenance", "priority": "High", "status": "Open", "title": "Voltage drop in B Block", "description": "Three phase power trip and flickering lights in B Block", "created_at": (base_t - timedelta(hours=2)).isoformat()},
        {"id": 3, "ward": "C Block", "floor": "Ground Floor", "category": "Electricity & Maintenance", "priority": "Medium", "status": "Open", "title": "Power outage C Block", "description": "Voltage drop and power trip in C Block classrooms", "created_at": (base_t - timedelta(hours=2.5)).isoformat()},
        {"id": 4, "ward": "Girls Hostel", "floor": "2nd Floor", "category": "Water Supply & Washrooms", "priority": "Medium", "status": "Open", "title": "No water Girls Hostel", "description": "No water supply in taps on 2nd floor washrooms", "created_at": (base_t - timedelta(hours=1)).isoformat()},
        {"id": 5, "ward": "Boys Hostel", "floor": "3rd Floor", "category": "Water Supply & Washrooms", "priority": "Medium", "status": "Open", "title": "Low water pressure Boys Hostel", "description": "No water supply in taps on 3rd floor washrooms", "created_at": (base_t - timedelta(hours=1.5)).isoformat()},
        {"id": 6, "ward": "Central Canteen", "floor": "Ground Floor", "category": "Canteen & Food Quality", "priority": "Low", "status": "Open", "title": "Cold food", "description": "Lunch chapati was cold at counter", "created_at": (base_t - timedelta(hours=3)).isoformat()},
    ]

    # 1. ST-ICK
    cascades = detect_cascading_incidents(synthetic_incidents, time_window_hours=24.0)
    clustered_ids = {cid for c in cascades for cid in c["complaint_ids"]}
    isolated_dispatches = len(synthetic_incidents)
    stick_dispatches = len(cascades) + (isolated_dispatches - len(clustered_ids))

    # 2. GPS-Only DBSCAN (eps ~ 50m = 0.00045 deg; buildings are ~80-160m apart)
    coords = np.array([[CAMPUS_GEO_DATA[c["ward"]]["lat"], CAMPUS_GEO_DATA[c["ward"]]["lon"]] for c in synthetic_incidents])
    labels = DBSCAN(eps=0.00045, min_samples=2).fit_predict(coords)
    dbscan_clusters = len({lb for lb in labels if lb != -1})
    dbscan_noise = sum(1 for lb in labels if lb == -1)
    dbscan_dispatches = dbscan_clusters + dbscan_noise

    return {
        "total_open_incidents": isolated_dispatches,
        "dispatches_isolated": isolated_dispatches,
        "dispatches_dbscan_gps": dbscan_dispatches,
        "dispatches_with_stick": stick_dispatches,
        "stick_reduction_pct": round((1.0 - stick_dispatches / isolated_dispatches) * 100, 1),
        "cascades_detected": len(cascades),
    }


def generate_figures(cls_res: dict, oof_store: dict, ncm_label: str, noise_res: list, stick_res: dict):
    """Generate publication-grade Matplotlib figures."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    # 1. Reliability Diagram (ECE): Uncalibrated LinearSVC vs. NCM-Net Calibrated
    fig, ax = plt.subplots(figsize=(6, 4.5), dpi=160)
    ax.plot([0, 1], [0, 1], "k--", label="Perfect Calibration")
    for label_key, style, display_name in [
        ("TF-IDF + LinearSVC (Uncalibrated, T=1.0)", "s-", "Uncalibrated LinearSVC"),
        (ncm_label, "o-", "NCM-Net (Temp-Calibrated)"),
    ]:
        _, probs_list, classes_ref = oof_store[label_key]
        bins = np.linspace(0, 1, 11)
        bin_confs, bin_accs = [], []
        for b in range(10):
            in_bin = [
                (max(p), 1.0 if classes_ref[int(p.index(max(p)))] == y else 0.0)
                for p, y in zip(probs_list, TRAIN_LABELS)
                if bins[b] <= max(p) < (bins[b + 1] + (1e-6 if b == 9 else 0.0))
            ]
            if in_bin:
                bin_confs.append(sum(x[0] for x in in_bin) / len(in_bin))
                bin_accs.append(sum(x[1] for x in in_bin) / len(in_bin))
        ax.plot(bin_confs, bin_accs, style, linewidth=2, label=f"{display_name} (ECE={cls_res[label_key]['ece']:.3f})")
    ax.set_xlabel("Predicted Confidence")
    ax.set_ylabel("Empirical Accuracy")
    ax.set_title("Reliability Diagram (5-Fold OOF)")
    ax.legend(loc="lower right", fontsize=8.5)
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig1_ece_reliability.png")
    plt.close(fig)

    # 2. Mondrian Conformal Coverage Sweep
    sweep = cls_res[ncm_label]["conformal_sweep"]
    alphas = [0.05, 0.10, 0.15, 0.20]
    targets = [sweep[f"alpha={a:.2f}"]["target_coverage"] * 100 for a in alphas]
    emp = [sweep[f"alpha={a:.2f}"]["empirical_coverage"] * 100 for a in alphas]
    singletons = [sweep[f"alpha={a:.2f}"]["singleton_rate"] * 100 for a in alphas]

    fig, ax1 = plt.subplots(figsize=(6, 4.5), dpi=160)
    ax1.plot(alphas, targets, "k--", label="Target Coverage (1 - alpha)")
    ax1.plot(alphas, emp, "o-", color="#1971c2", linewidth=2, label="Empirical Mondrian Coverage (%)")
    ax1.plot(alphas, singletons, "s--", color="#2b8a3e", linewidth=2, label="Autonomous Singleton Rate (%)")
    ax1.set_xlabel("Significance Level (alpha)")
    ax1.set_ylabel("Percentage (%)")
    ax1.set_title("Mondrian Conformal Coverage & Singleton Dispatch Rate")
    ax1.set_ylim(25, 102)
    ax1.legend(loc="lower left", fontsize=8.5)
    ax1.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_conformal_sweep.png")
    plt.close(fig)

    # 3. AG-CMA Visual Noise Stress Test
    rates = [int(r["noise_rate"] * 100) for r in noise_res]
    naive_f1 = [r["naive_fusion_f1"] * 100 for r in noise_res]
    agcma_f1 = [r["ag_cma_f1"] * 100 for r in noise_res]

    fig, ax = plt.subplots(figsize=(6, 4.5), dpi=160)
    ax.plot(rates, naive_f1, "s--", color="#e03131", linewidth=2, label="Naive Late Fusion (50/50)")
    ax.plot(rates, agcma_f1, "o-", color="#1971c2", linewidth=2, label="NCM-Net (AG-CMA Gate)")
    ax.set_xlabel("Corrupted / Blank Image Injection Rate (%)")
    ax.set_ylabel("Out-of-Fold Macro-F1 (%)")
    ax.set_title("AG-CMA Noise Immunity Stress Test")
    ax.legend(loc="lower left", fontsize=9)
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig3_agcma_noise_resilience.png")
    plt.close(fig)

    # 4. ST-ICK vs. DBSCAN Dispatch Reduction
    fig, ax = plt.subplots(figsize=(5.5, 4.2), dpi=160)
    methods = ["Isolated\nDispatch", "GPS-Only\nDBSCAN", "NCM-Net\nST-ICK"]
    counts = [stick_res["dispatches_isolated"], stick_res["dispatches_dbscan_gps"], stick_res["dispatches_with_stick"]]
    bars = ax.bar(methods, counts, color=["#868e96", "#f08c00", "#2b8a3e"], width=0.5)
    ax.bar_label(bars, padding=3)
    ax.set_ylabel("Required Technician Dispatches")
    ax.set_title("Utility Cascade Dispatch Reduction")
    ax.set_ylim(0, max(counts) + 1.5)
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig4_stick_vs_dbscan.png")
    plt.close(fig)


def main():
    cls_res, oof_store, ncm_label = evaluate_classification_baselines()
    _, oof_probs, classes_ref = oof_store[ncm_label]
    noise_res = evaluate_ag_cma_noise_stress(oof_probs, classes_ref)
    fol_res = evaluate_neuro_symbolic_safety()
    stick_res = evaluate_stick_vs_dbscan()

    generate_figures(cls_res, oof_store, ncm_label, noise_res, stick_res)

    payload = {
        "dataset_samples": len(TRAIN_TEXTS),
        "classification_benchmarks": cls_res,
        "ag_cma_noise_stress": noise_res,
        "neuro_symbolic_safety": fol_res,
        "stick_cascade_clustering": stick_res,
    }
    (OUT_DIR / "benchmark_results.json").write_text(json.dumps(payload, indent=2))

    lines = [
        "# NCM-Net Reproducible Benchmark Results",
        f"Dataset: **{len(TRAIN_TEXTS)}** PCU Campus & Surrounding Area grievances (5-fold stratified CV)\n",
        "## 1. Classification & Calibration Comparison",
        "| Model | Accuracy | Macro-F1 | ECE (Lower is Better) |",
        "| :--- | :---: | :---: | :---: |",
    ]
    for m, stats in cls_res.items():
        lines.append(f"| {m} | {stats['accuracy']*100:.2f}% | {stats['macro_f1']*100:.2f}% | {stats['ece']:.4f} |")

    ncm = cls_res[ncm_label]
    sig = ncm["mcnemar_vs_tfidf_svc"]
    lines += [
        "",
        f"Optimal Temperature $T^*$: **{ncm['optimal_temperature']}**",
        f"McNemar's Test vs. TF-IDF LinearSVC: $\\chi^2 = {sig['chi2']}$, $p = {sig['p_value']}$ (wins={sig['b_10']}, losses={sig['b_01']})",
        "",
        "## 2. Mondrian Conformal Prediction & Deferral Sweep",
        "| Alpha | Target | Empirical Coverage | Avg Set Size | Singleton Rate | Vision Compute Saved |",
        "| :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for a_key, cstats in ncm["conformal_sweep"].items():
        lines.append(
            f"| {a_key} | {cstats['target_coverage']*100:.0f}% | {cstats['empirical_coverage']*100:.2f}% | "
            f"{cstats['avg_set_size']} | {cstats['singleton_rate']*100:.1f}% | {cstats['vision_compute_saved_pct']:.1f}% |"
        )

    lines += [
        "",
        "## 3. Out-of-Fold AG-CMA Visual Noise Stress Test",
        "| Blank/Mismatched Image Rate | Naive Late Fusion Macro-F1 | AG-CMA Macro-F1 |",
        "| :---: | :---: | :---: |",
    ]
    for r in noise_res:
        lines.append(f"| {int(r['noise_rate']*100)}% | {r['naive_fusion_f1']*100:.2f}% | {r['ag_cma_f1']*100:.2f}% |")

    lines += [
        "",
        "## 4. Neuro-Symbolic FOL + Semantic Grounding Recall",
        f"- Statistical-Only Hazard Recall: **{fol_res['statistical_only_recall']*100:.1f}%**",
        f"- Neuro-Symbolic FOL + Semantic NLI Recall: **{fol_res['neuro_symbolic_fol_recall']*100:.1f}%**",
        "",
        "## 5. ST-ICK vs. GPS-Only DBSCAN Cascade Clustering",
        f"- Isolated Dispatches: **{stick_res['dispatches_isolated']}**",
        f"- GPS-Only DBSCAN Dispatches: **{stick_res['dispatches_dbscan_gps']}**",
        f"- ST-ICK Topological Dispatches: **{stick_res['dispatches_with_stick']}** (**{stick_res['stick_reduction_pct']}% reduction**)",
    ]

    (OUT_DIR / "benchmark_tables.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
