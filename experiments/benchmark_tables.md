# NCM-Net Reproducible Benchmark Results
Dataset: **575** PCU Campus & Surrounding Area grievances (5-fold stratified CV)

## 1. Classification & Calibration Comparison
| Model | Accuracy | Macro-F1 | ECE (Lower is Better) |
| :--- | :---: | :---: | :---: |
| TF-IDF + MultinomialNB | 79.13% | 78.58% | 0.3634 |
| TF-IDF + LogisticRegression | 84.70% | 84.07% | 0.4827 |
| TF-IDF + LinearSVC (Uncalibrated, T=1.0) | 85.57% | 85.10% | 0.4757 |
| NCM-Net (MiniLM + Calibrated + Mondrian) | 89.74% | 89.75% | 0.0243 |

Optimal Temperature $T^*$: **0.2871**
McNemar's Test vs. TF-IDF LinearSVC: $\chi^2 = 6.1512$, $p = 0.013133$ (wins=55, losses=31)

## 2. Mondrian Conformal Prediction & Deferral Sweep
| Alpha | Target | Empirical Coverage | Avg Set Size | Singleton Rate | Vision Compute Saved |
| :---: | :---: | :---: | :---: | :---: | :---: |
| alpha=0.05 | 95% | 96.52% | 1.313 | 73.2% | 70.3% |
| alpha=0.10 | 90% | 91.83% | 1.073 | 92.7% | 75.0% |
| alpha=0.15 | 85% | 89.74% | 1.002 | 99.8% | 75.0% |
| alpha=0.20 | 80% | 89.74% | 1.0 | 100.0% | 75.0% |

## 3. Out-of-Fold AG-CMA Visual Noise Stress Test
| Blank/Mismatched Image Rate | Naive Late Fusion Macro-F1 | AG-CMA Macro-F1 |
| :---: | :---: | :---: |
| 0% | 89.75% | 89.75% |
| 20% | 87.24% | 89.75% |
| 40% | 84.62% | 89.75% |
| 60% | 82.77% | 89.75% |
| 80% | 80.29% | 89.75% |

## 4. Neuro-Symbolic FOL + Semantic Grounding Recall
- Statistical-Only Hazard Recall: **30.0%**
- Neuro-Symbolic FOL + Semantic NLI Recall: **90.0%**

## 5. ST-ICK vs. GPS-Only DBSCAN Cascade Clustering
- Isolated Dispatches: **6**
- GPS-Only DBSCAN Dispatches: **6**
- ST-ICK Topological Dispatches: **3** (**50.0% reduction**)