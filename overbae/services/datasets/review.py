"""The warnings a dataset version's consumers show."""

from __future__ import annotations


def warnings(dataset, cell, *, capability=None) -> list[str]:
    findings = list(
        [
            warning
            for report in cell.intent_report.values()
            for warning in report.get("warnings", [])
        ]
    )
    contract = cell.capability_report or {}
    if contract and not contract.get("ok"):
        findings.append(contract.get("reason") or "Rows do not match the capability.")
    if capability is not None and dataset.capability_id != capability.id:
        findings.append(f"This dataset has not been reviewed for {capability.name}.")
    return findings
