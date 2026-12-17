"""Pharmacy Safety Agent (AG-5, autonomy L1). Checks interactions, allergies,
dose ranges and stock against the knowledge base; every warning cites its
source; the pharmacist approves, adjusts or overrides with a reason."""
from __future__ import annotations

from functools import lru_cache
from itertools import combinations

from ..base import BaseAgent, Ctx
from ..rag import KB_DIR

INTERACTION_SRC = "kb/drug_interactions.md#Interaction table"
ALLERGY_SRC = "kb/drug_interactions.md#Allergy cross-reactivity"
DOSE_SRC = "kb/dosage_reference.md#Maximum adult daily dose"


def _tables(path) -> list[list[dict]]:
    tables, cur, header = [], None, None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if header is None:
                header, cur = cells, []
            elif set("".join(cells)) <= set("-: "):
                continue
            else:
                cur.append(dict(zip(header, cells)))
        elif header is not None:
            tables.append(cur)
            header, cur = None, None
    if header is not None:
        tables.append(cur)
    return tables


@lru_cache
def knowledge() -> dict:
    inter, allergy = _tables(KB_DIR / "drug_interactions.md")
    (dose,) = _tables(KB_DIR / "dosage_reference.md")
    return {"interactions": inter, "allergy": allergy, "max_dose": {r["drug"]: float(r["max_daily_mg"]) for r in dose}}


def check(items: list[dict], allergies: list[dict]) -> list[dict]:
    kb = knowledge()
    drugs = [i["drug"].lower() for i in items]
    warnings = []
    for a, b in combinations(sorted(set(drugs)), 2):
        for row in kb["interactions"]:
            if {row["drug_a"], row["drug_b"]} == {a, b}:
                warnings.append({"type": "interaction", "severity": row["severity"], "drugs": [a, b],
                                 "message": f"{a} + {b}: {row['effect']}", "source": INTERACTION_SRC})
    for al in allergies:
        sub = al["substance"].lower()
        for d in drugs:
            hit = d == sub or any(r["allergen"] == sub and r["avoid"] == d for r in kb["allergy"])
            if hit:
                sev = "high" if d == sub else next(r["severity"] for r in kb["allergy"]
                                                   if r["allergen"] == sub and r["avoid"] == d)
                warnings.append({"type": "allergy", "severity": sev, "drugs": [d],
                                 "message": f"Patient allergy '{al['substance']}' conflicts with {d}",
                                 "source": ALLERGY_SRC})
    for i in items:
        d = i["drug"].lower()
        daily = float(i["dose_mg"]) * int(i["frequency_per_day"])
        limit = kb["max_dose"].get(d)
        if limit is not None and daily > limit:
            warnings.append({"type": "dose", "severity": "high", "drugs": [d],
                             "message": f"{d} daily dose {daily:g} mg exceeds the maximum {limit:g} mg",
                             "source": DOSE_SRC})
    return warnings


class PharmacySafetyAgent(BaseAgent):
    name = "pharmacy_safety"
    description = "Checks prescriptions for interactions, allergy conflicts, dose limits and stock."
    autonomy = "L1 (pharmacist approves or overrides with reason)"
    skills = {"check": "Safety check a prescription in the pharmacy queue"}

    def skill_check(self, data: dict, ctx: Ctx) -> dict:
        rx = self.tool(ctx, "pharmacy.get_prescription", prescription_id=data["prescription_id"])
        allergies = self.tool(ctx, "emr.get_allergies", patient_id=rx["patient_id"]).get("items", [])
        warnings = check(rx["items"], allergies)
        for i in rx["items"]:
            qty = int(i["frequency_per_day"]) * int(i["days"])
            stock = self.tool(ctx, "pharmacy.check_stock", drug=i["drug"])
            if stock.get("error"):
                warnings.append({"type": "formulary", "severity": "moderate", "drugs": [i["drug"]],
                                 "message": f"{i['drug']} is not in the formulary", "source": "pharmacy-service:stock"})
            elif stock["stock"] < qty:
                warnings.append({"type": "stock", "severity": "moderate", "drugs": [i["drug"]],
                                 "message": f"Only {stock['stock']} units of {i['drug']} in stock; {qty} needed",
                                 "source": "pharmacy-service:/v1/pharmacy/stock"})
        self.tool(ctx, "pharmacy.save_safety_warnings", prescription_id=rx["prescription_id"], warnings=warnings)
        return {"prescription_id": rx["prescription_id"], "patient_id": rx["patient_id"], "warnings": warnings,
                "highest_severity": max((w["severity"] for w in warnings),
                                        key=lambda s: {"moderate": 1, "high": 2}.get(s, 0), default="none"),
                "next_step": "Pharmacist reviews: approve, adjust, or override with a reason."}
