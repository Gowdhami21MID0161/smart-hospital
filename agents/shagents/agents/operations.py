"""Operations Agent (AG-7, autonomy L1 advisory). Parallel fan-out over the
operations tools; every figure in the brief cites the query it came from."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from opentelemetry import context as otel_context

from ..base import BaseAgent, Ctx

SURGE = {"occupancy": 0.85, "ward_occupancy": 0.9, "avg_wait_min": 30, "waiting": 10, "no_show_rate": 0.25}


class OperationsAgent(BaseAgent):
    name = "operations"
    description = "Daily operations brief, occupancy and no-show risk, surge warnings."
    autonomy = "L1 (advisory only)"
    skills = {"brief": "Daily operations brief with surge warnings"}

    def skill_brief(self, data: dict, ctx: Ctx) -> dict:
        calls = {"occupancy": "operations.get_occupancy", "waits": "operations.get_waiting_times",
                 "stock": "operations.get_stock_alerts", "metrics": "operations.query_metrics"}
        parent = otel_context.get_current()

        def run(tool):
            token = otel_context.attach(parent)  # keep the fan-out in the same trace
            try:
                return self.tool(ctx, tool)
            except Exception as exc:
                return {"error": str(exc)}
            finally:
                otel_context.detach(token)

        with ThreadPoolExecutor(max_workers=4) as pool:
            res = dict(zip(calls, pool.map(run, calls.values())))
        figures, warnings, recs = [], [], []

        def fig(label, value, source):
            figures.append({"label": label, "value": value, "source": source})

        occ = res["occupancy"]
        if "error" not in occ:
            fig("Overall bed occupancy", f"{occ['overall_ratio']:.0%} ({occ['occupied']}/{occ['total_beds']})", occ["source"])
            if occ["overall_ratio"] >= SURGE["occupancy"]:
                warnings.append(f"Bed occupancy {occ['overall_ratio']:.0%} is at or above {SURGE['occupancy']:.0%}")
                recs.append("Expedite planned discharges and review elective admissions")
            for w, v in occ["wards"].items():
                if v["ratio"] >= SURGE["ward_occupancy"]:
                    warnings.append(f"Ward {w} occupancy {v['ratio']:.0%}")
                    recs.append(f"Open overflow beds or transfer stable patients from {w}")
        waits = res["waits"]
        if "error" not in waits:
            for d, m in waits["avg_wait_min"].items():
                fig(f"Average OPD wait, {d}", f"{m} min", waits["source"])
                if m > SURGE["avg_wait_min"]:
                    warnings.append(f"OPD wait in {d} is {m} min")
                    recs.append(f"Add a doctor or move walk-ins from {d} to free slots")
            total_wait = sum(waits["currently_waiting"].values())
            fig("Patients currently waiting", total_wait, waits["source"])
            if total_wait > SURGE["waiting"]:
                warnings.append(f"{total_wait} patients waiting")
        m = res["metrics"]
        if "error" not in m:
            a = m["appointments"]
            fig("Appointments today", a["total_booked"], a["source"])
            fig("No-show rate today", f"{a['no_show_rate']:.0%}", a["source"])
            if a["no_show_rate"] > SURGE["no_show_rate"]:
                warnings.append(f"No-show rate {a['no_show_rate']:.0%}")
                recs.append("Send extra reminders and offer released slots to the waiting list")
            lab = m["lab"]
            fig("Lab results today", lab["resulted_today"], lab["source"])
            fig("Average lab turnaround", f"{lab['avg_turnaround_min']} min" if lab["avg_turnaround_min"] is not None
                else "n/a", lab["source"])
            fig("Open critical lab alerts", lab["open_critical_alerts"], lab["source"])
            if lab["open_critical_alerts"]:
                warnings.append(f"{lab['open_critical_alerts']} critical lab alert(s) not acknowledged")
                recs.append("Clinical lead to follow up unacknowledged critical results")
        st = res["stock"]
        if "error" not in st:
            low = [f"{i['id']} ({i['stock']})" for i in st["items"]]
            fig("Medicines at or below reorder level", ", ".join(low) or "none", st["source"])
            if low:
                recs.append("Raise purchase orders for: " + ", ".join(i["id"] for i in st["items"]))
        errors = [k for k, v in res.items() if "error" in v]
        surge = bool(warnings)
        brief = [f"Operations brief {datetime.now():%d %b %Y %H:%M}" + (" - SURGE WARNING" if surge else "")]
        brief += [f"- {f['label']}: {f['value']} [{f['source']}]" for f in figures]
        if warnings:
            brief.append("Warnings: " + "; ".join(warnings))
        if recs:
            brief.append("Recommendations (advisory): " + "; ".join(dict.fromkeys(recs)))
        return {"surge_warning": surge, "warnings": warnings, "recommendations": list(dict.fromkeys(recs)),
                "figures": figures, "brief": "\n".join(brief), "unavailable_sources": errors}
