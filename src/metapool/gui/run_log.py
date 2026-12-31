"""Run-log lines about time and memory, from results/resources.json
(runtime/resources.py writes it in Linux, in English; the words here are the window's), and about the trimming of the reads."""
from __future__ import annotations

from metapool.gui.i18n import number, percent


def _clock(seconds: float) -> str:
    hours, rest = divmod(int(round(seconds)), 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}"


def resource_lines(resources: dict, t=lambda text, **values: text.format(**values)) -> list[str]:
    """Lines of the run log (run_log.txt) about time and memory."""
    lines = []
    system = resources.get("system") or {}
    if system.get("memory_total_mib"):
        lines.append(t("Linux memory: {value} GiB, processors: {cpus}, kernel {kernel}",
                       value=round(system["memory_total_mib"] / 1024, 1), cpus=system.get("cpu_count"),
                       kernel=system.get("kernel")))
    if resources.get("peak_mib") is not None:
        share = resources.get("peak_share_of_limit")
        lines.append(t("Memory peak (Kaiju and coordinators): {value} GiB", value=round(resources["peak_mib"] / 1024, 1))
                     + (t(" — {share} of the limit", share=percent(100 * share)) if share is not None else ""))
    stages = resources.get("stages") or []
    if stages:
        lines.append(t("Stages (time, peak of one process):"))
        for stage in stages:
            peak = "—" if stage.get("peak_mib") is None else f"{stage['peak_mib'] / 1024:.1f} GiB"
            wall = stage.get("wall_seconds")
            # parallel parts overlap; the stage's real time first, the processes' sum after
            shown = _clock(wall if wall is not None else stage["seconds"])
            if wall is not None and stage["seconds"] - wall >= 1:
                shown += t(" (processes together {time})", time=_clock(stage["seconds"]))
            lines.append(f"  {stage['stage']}: {stage['commands']} ×, {shown}, {peak}")
    return lines


def trimming_lines(trimming: list | None, samples: list[dict], t=lambda text, **values: text.format(**values)) -> list[str]:
    """Lines of the run log about samples that `metapool trim` went over before (trim/provenance.py)."""
    if not trimming:
        return []
    from metapool.trim.trim import adapters_named
    lines = ["", t("Trimming of the reads (fastp):")]
    for sample, entry in zip(samples, trimming):
        place = f"{sample['number']:02d}"
        if entry is None:
            lines.append(t("  {number}  {label}: not trimmed by MetaPool", number=place, label=sample["label"]))
            continue
        before, kept = entry["records_before"], entry["kept"]
        lines.append(t("  {number}  {label}: before trimming {before}, left out {left} ({share}), kept {kept}; adapters: {adapters}",
                       number=place, label=sample["label"], before=number(before), left=number(before - kept), kept=number(kept),
                       share=percent(100 * (before - kept) / before if before else 0.0, 2),
                       adapters=adapters_named(entry["adapters"], entry["paired"], t)))
    return lines
