"""Build standalone Windows office package: office_release/TallyReadOnlySyncAgent.exe"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE_DIR = ROOT / "office_release"


def main() -> None:
    RELEASE_DIR.mkdir(exist_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onefile",
        "--clean",
        "--name",
        "TallyReadOnlySyncAgent",
        "--distpath",
        str(RELEASE_DIR),
        "--workpath",
        str(ROOT / "build" / "pyinstaller"),
        "--specpath",
        str(ROOT / "build"),
        str(ROOT / "sync_agent" / "agent.py"),
    ]
    print("Running PyInstaller:", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))

    # Copy config template only if not already customized
    target_cfg = RELEASE_DIR / "agent_config.yaml"
    if not target_cfg.exists():
        shutil.copy2(
            ROOT / "sync_agent" / "agent_config.example.yaml",
            target_cfg,
        )

    # Create 1-click safe pre-flight test script
    (RELEASE_DIR / "1_TEST_CONNECTION_SAFE.bat").write_text(
        "@echo off\n"
        "echo ============================================================\n"
        "echo   Running SAFE READ-ONLY Tally Connection Diagnostic...\n"
        "echo   (Writes ZERO data to Tally and ZERO data to Cloud)\n"
        "echo ============================================================\n"
        "\"%~dp0TallyReadOnlySyncAgent.exe\" --config \"%~dp0agent_config.yaml\" --verify-only\n"
        "echo.\n"
        "pause\n",
        encoding="utf-8",
    )

    # Create 1-click silent background installer for the standalone .exe
    (RELEASE_DIR / "2_INSTALL_BACKGROUND_SERVICE.ps1").write_text(
        "<#\n"
        ".SYNOPSIS\n"
        "  Installs TallyReadOnlySyncAgent.exe to run silently on Windows startup.\n"
        "#>\n"
        "$TaskName = 'TallyReadOnlyAISyncAgent'\n"
        "$Folder = Split-Path -Parent $MyInvocation.MyCommand.Path\n"
        "$ExePath = Join-Path $Folder 'TallyReadOnlySyncAgent.exe'\n"
        "$CfgPath = Join-Path $Folder 'agent_config.yaml'\n"
        "if (-not (Test-Path $ExePath)) { Write-Error 'TallyReadOnlySyncAgent.exe not found!'; exit 1 }\n"
        "$Action = New-ScheduledTaskAction -Execute $ExePath -Argument \"--config `\"$CfgPath`\"\" -WorkingDirectory $Folder\n"
        "$Trigger = New-ScheduledTaskTrigger -AtStartup\n"
        "$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)\n"
        "Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description 'Read-Only TallyPrime to Cloud AI Sync Agent' -Force\n"
        "Start-ScheduledTask -TaskName $TaskName\n"
        "Write-Host 'SUCCESS: TallyReadOnlySyncAgent is installed and running silently in the background!' -ForegroundColor Green\n",
        encoding="utf-8",
    )

    # Create 1-click safe full read-only resync script (ideal for lunch/after-hours exact refresh)
    (RELEASE_DIR / "3_SAFE_FULL_RESYNC_ONCE.bat").write_text(
        "@echo off\n"
        "echo ============================================================\n"
        "echo   Running SAFE READ-ONLY Full Refresh to Cloud DB...\n"
        "echo   (100%% Read-Only Export XML; never modifies TallyPrime)\n"
        "echo ============================================================\n"
        "\"%~dp0TallyReadOnlySyncAgent.exe\" --config \"%~dp0agent_config.yaml\" --full-resync\n"
        "echo.\n"
        "pause\n",
        encoding="utf-8",
    )

    # Plain-English office setup checklist for owner / accountant
    (RELEASE_DIR / "OFFICE_SETUP_CHECKLIST.txt").write_text(
        "====================================================================\n"
        "  TALLY READ-ONLY OFFICE SYNC AGENT — SAFE SETUP GUIDE\n"
        "====================================================================\n\n"
        "SAFETY GUARANTEE (WHY THIS CAN NEVER EDIT OR CORRUPT TALLY):\n"
        "  1. NEVER touches or opens Tally's .900 data files on disk.\n"
        "  2. Connects ONLY via TallyPrime's official HTTP XML port (9000).\n"
        "  3. Hard-coded Read-Only Firewall inside the executable blocks ANY\n"
        "     Import, Create, Alter, Delete, or Cancel XML before it leaves.\n"
        "  4. Sequential, polite requests — zero lag for employees in Tally.\n"
        "  5. Outbound HTTPS only — zero router/firewall ports opened.\n\n"
        "STEP 1 — ENABLE TALLYPRIME READ-ONLY XML PORT (ONCE ON OFFICE PC)\n"
        "  In TallyPrime:\n"
        "    Press F1 (Help) -> Settings -> Connectivity -> Client/Server Configuration\n"
        "    - TallyPrime acts as : Both (or Server)\n"
        "    - Enable ODBC        : Yes\n"
        "    - Port               : 9000\n"
        "    Restart TallyPrime.\n\n"
        "STEP 2 — COPY THIS FOLDER TO THE OFFICE PC (e.g. C:\\TallyReadOnlySync)\n"
        "  (Choose the main Tally Server PC or ONE LAN PC that has internet.)\n\n"
        "STEP 3 — EDIT agent_config.yaml IN NOTEPAD\n"
        "  - cloud_api_url   : Paste your deployed Cloud Server URL\n"
        "  - sync_api_key    : Paste your exact SYNC_API_KEY\n"
        "  - tally_endpoints : Keep http://localhost:9000 (and optionally add\n"
        "                      other office LAN PCs like http://192.168.1.11:9000)\n\n"
        "STEP 4 — TEST SAFELY FIRST\n"
        "  Double-click: 1_TEST_CONNECTION_SAFE.bat\n"
        "  Confirm it shows [OK] with your real company names and Cloud API [OK].\n\n"
        "STEP 5 — ENABLE SILENT AUTO-START\n"
        "  Right-click '2_INSTALL_BACKGROUND_SERVICE.ps1' -> Run with PowerShell.\n"
        "  Done! Whenever Tally is open, changes sync automatically every 60s.\n"
        "  When employees shut Tally off in the evening, your Telegram bot\n"
        "  continues answering from the cloud 24/7 anywhere in India.\n",
        encoding="utf-8",
    )

    print(f"\nBuilt standalone office release in: {RELEASE_DIR}")


if __name__ == "__main__":
    main()
