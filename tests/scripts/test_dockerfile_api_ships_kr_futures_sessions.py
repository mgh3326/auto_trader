from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_api_image_ships_only_the_kr_futures_session_research_closure() -> None:
    dockerfile = (ROOT / "Dockerfile.api").read_text(encoding="utf-8")

    assert (
        "COPY --chown=appuser:appuser research/kr_futures_sessions/ "
        "./research/kr_futures_sessions/"
    ) in dockerfile
    assert (
        "COPY --chown=appuser:appuser research/experiments/registry.json "
        "./research/experiments/"
    ) in dockerfile
    assert (
        "research/experiments/manifests/hk-7315-futures-day-night.json "
        "./research/experiments/manifests/hk-7315-futures-day-night.json"
    ) in dockerfile
