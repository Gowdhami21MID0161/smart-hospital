# Deployment screenshots

Put your deployment screenshots (PNG or JPG) in this folder. `scripts/ui_walkthrough.py` adds every image here
to `docs/UI_Walkthrough_Report.pdf` as a "Deployment" step, in file-name order.

Name them `NN_short-description.png`; the part after the number becomes the step title, for example
`01_container-apps.png` becomes "Deployment: container apps".

## Azure (after you deploy with `scripts/deploy_azure.ps1`)

In the Azure portal (https://portal.azure.com), open your resource group and press **Win + Shift + S** to capture:

| File name | What to capture |
|---|---|
| `01_resource-group.png` | Resource group → Overview: the list of all resources |
| `02_container-apps.png` | Container Apps list: every service with status *Running* |
| `03_gateway-app.png` | The gateway Container App → Overview, showing its URL |
| `04_live-website.png` | The gateway URL open in your browser (the sign-in page) |
| `05_application-insights.png` | Application Insights → Application map |
| `06_workbooks.png` | Monitor → Workbooks: the six Smart Hospital workbooks |
| `07_alert-rules.png` | Monitor → Alerts → Alert rules |
| `08_service-bus.png` | Service Bus namespace → Topics |
| `09_github-actions.png` | GitHub → Actions: a green CI and deploy run |

## Docker (local)

The report already captures `docker compose ps` automatically. For more, take screenshots of Docker Desktop →
Containers (the `smarthospital` group) and save them here, e.g. `10_docker-desktop.png`.

Then regenerate the report:

```powershell
..\.venv\Scripts\python scripts\ui_walkthrough.py
```
