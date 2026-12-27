# Glossary

| Term | Meaning |
|---|---|
| Observation | Raw or processed sensor report; not a WorldState fact. |
| Open-vocabulary detection | An `Observation` with `detector: open_vocabulary`, a non-empty model `source` and `confidence` strictly below 1.0; it may leave `attributes.identity` unresolved for the verifier. |
| WorldState | Deterministic state derived from ordered events. |
| TaskGraph | Typed high-level steps; never joint commands. |
| SemanticAction | A validated action request such as `grasp` or `place`. |
| ActionResult | Execution outcome from Motion / Robot Runtime. |
| VerificationResult | World Model decision backed by evidence. |
| Scenario Manifest | Versioned scene, seed, task and fault configuration. |
| Oracle | Simulator ground truth; excluded from sensor metrics. |
