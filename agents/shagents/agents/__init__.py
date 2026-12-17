from .billing_insurance import BillingInsuranceAgent
from .clinical_docs import ClinicalDocsAgent
from .concierge import ConciergeAgent
from .lab_results import LabResultsAgent
from .operations import OperationsAgent
from .pharmacy_safety import PharmacySafetyAgent
from .triage import TriageAgent

AGENTS = {a.name: a for a in (ConciergeAgent(), TriageAgent(), ClinicalDocsAgent(), LabResultsAgent(),
                              PharmacySafetyAgent(), BillingInsuranceAgent(), OperationsAgent())}
