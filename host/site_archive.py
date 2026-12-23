"""Read-only site index over already archived resources, without credential payloads."""

from __future__ import annotations

import re
from typing import Any

from .document_parser import normalize_document_site
from .state_common import build_secret_redactor


_HOST = re.compile(r"(?<![a-z0-9_.@-])(?:[a-z0-9-]+\.)+[a-z0-9-]+(?::[0-9]{1,5})?(?![a-z0-9_@:-])", re.I | re.ASCII)


def archive_domain(raw: str) -> str:
    try:
        return normalize_document_site(raw)
    except ValueError:
        return ""


def site_archive(store: Any, selected: str = "") -> dict:
    by_site: dict[str, dict] = {}
    links: dict[str, set[str]] = {}
    runs = []
    scrub = build_secret_redactor([("", value) for _, value in store.require_redaction_pairs()], apply_patterns=True)
    with store._connect() as conn:
        resources = conn.execute("""
            SELECT site, 'docs', source_run_id, updated_at FROM research_documents
            UNION ALL SELECT site, 'sources', source_run_id, updated_at FROM source_scripts
            UNION ALL SELECT entry.site, 'vault', proposal.run_id, entry.updated_at FROM vault_entries entry
                LEFT JOIN approval_proposals proposal ON proposal.target_id=entry.id
                AND proposal.kind='credential' AND proposal.status='approved'
        """)
        for raw, kind, origin, updated in resources:
            site = archive_domain(raw)
            if not site or (selected and site != selected) or scrub(site) != site:
                continue
            item = by_site.setdefault(site, {"site": site, "docs": 0, "sources": 0, "vault": 0,
                                             "runs": 0, "updated_at": 0, "vault_exact": True})
            item[kind] += 1
            item["updated_at"] = max(updated, item["updated_at"])
            if kind == "vault" and raw != site:
                item["vault_exact"] = False
            if origin:
                links.setdefault(origin, set()).add(site)
        if by_site:
            for run_id, title, updated in conn.execute("SELECT id,title,updated_at FROM agent_runs ORDER BY updated_at DESC"):
                domains = links.get(run_id, set()) | {match.lower() for match in _HOST.findall(title[:512])}
                for domain in domains & by_site.keys():
                    item = by_site[domain]
                    item["runs"] += 1
                    item["updated_at"] = max(updated, item["updated_at"])
                    if selected:
                        runs.append({"id": run_id, "title": scrub(title), "updated_at": updated})
    return {"sites": sorted(by_site.values(), key=lambda row: (-row["updated_at"], row["site"])), "runs": runs}
