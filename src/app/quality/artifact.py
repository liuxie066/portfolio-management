from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src import config

EXACT_COST_POLICY_VERSION = 'quality-policy-v2-exact-cost'


class QualityArtifactStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (config.get_data_dir() / "quality" / "status.v1.json")

    def publish(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.path)

    def read(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        producer = payload.get('producer') or {}
        if (producer.get('service') == 'portfolio-management'
                and producer.get('policy_version') != EXACT_COST_POLICY_VERSION):
            # A cached pre-upgrade artifact cannot establish the new cost proof.
            # Keep other datasets and the file itself unchanged; reads stay local.
            # Reuse the producer's renderer, including checks and incident
            # identity, instead of returning a half-degraded cached view.
            from .service import PMQualityService
            incidents = payload.setdefault('incidents', [])
            for dataset in payload.get('datasets', ()):
                if dataset.get('dataset_id') == 'pm.cost_basis' and dataset.get('status') == 'trusted':
                    observed_at = dataset.get('as_of_utc') or payload.get('observed_at_utc', '')
                    dataset.update(PMQualityService._dataset(
                        dataset_id='pm.cost_basis', account=(dataset.get('scope') or {}).get('account', ''),
                        status='unavailable', observed_at=observed_at,
                        reason_code='EXACT_COST_PROOF_VERSION_REQUIRED',
                        evidence_refs=dataset.get('evidence_refs', []),
                        blocked_consumers=PMQualityService._consumers('pm.cost_basis'),
                        freshness=dataset.get('freshness'),
                    ))
                    incidents[:] = [item for item in incidents if not (
                        item.get('subject_id') == 'pm.cost_basis' and item.get('scope') == dataset['scope'])]
                    incidents.append(PMQualityService._incident(
                        dataset, payload.get('observed_at_utc') or observed_at))
            counts = (payload.get('summary') or {}).get('dataset_counts')
            if isinstance(counts, dict):
                for status in counts:
                    counts[status] = sum(item.get('status') == status for item in payload.get('datasets', ()))
            if isinstance(payload.get('summary'), dict):
                payload['summary']['blocking_consumers'] = sorted({
                    consumer for item in payload.get('datasets', ()) for consumer in item.get('blocked_consumers', ())
                })
        return payload
