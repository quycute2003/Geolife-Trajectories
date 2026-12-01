"""Vẽ biểu đồ CP3 từ tệp JSON của benchmark_cp3_gke.py."""

import argparse
from collections.abc import Callable
from decimal import Decimal, ROUND_HALF_UP
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.ticker import FuncFormatter, MaxNLocator


ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = {
    "precomputed": "Tính sẵn (153)",
    "short": "Ngắn (117)",
    "typical": "Điển hình (101)",
    "long": "Dài (125)",
}
CONCURRENCIES = (1, 4, 8)
MODES = ("sync", "async")
COLORS = {"sync": "#00796F", "async": "#F2A900"}
INK = "#1D3033"
MUTED = "#4F666B"
GRID = "#E2EBEC"
STAGE_COLORS = ("#00A99D", "#F2A900", "#DFEAEB")


def decimal(value: float, places: int = 2) -> str:
    precision = Decimal(10) ** -places
    return str(Decimal(str(value)).quantize(precision, rounding=ROUND_HALF_UP)).replace(".", ",")


def read_cells(path: Path) -> dict:
    with path.open(encoding="utf-8-sig") as source:
        report = json.load(source)
    cells = {}
    for item in report["cells"]:
        key = (item["workload"], item["concurrency"], item["mode"])
        if key in cells:
            raise ValueError(f"Nhóm đo bị lặp: {key}.")
        cells[key] = item
    expected = {(workload, c, mode) for workload in WORKLOADS for c in CONCURRENCIES for mode in MODES}
    if set(cells) != expected:
        raise ValueError("Cần đủ 24 nhóm đo của bốn tác vụ, ba mức đồng thời và hai chế độ.")
    return cells


def figure_row(count: int, title: str, subtitle: str):
    figure, axes = plt.subplots(1, count, figsize=(14, 4.7), facecolor="white")
    figure.subplots_adjust(left=0.065, right=0.985, top=0.70, bottom=0.21, wspace=0.40)
    figure.text(0.065, 0.92, title, fontsize=23, color=INK, fontweight="bold")
    figure.text(0.065, 0.85, subtitle, fontsize=12, color=MUTED)
    for ax in axes:
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(axis="both", colors=MUTED, length=0, labelsize=10)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
        ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:g}".replace(".", ",")))
        ax.grid(axis="y", color=GRID)
        ax.set_axisbelow(True)
    return figure, axes


def p95_seconds(cell: dict) -> float | None:
    field = "client_e2e" if cell["mode"] == "sync" else "client_poll_e2e"
    value = cell[field]["p95_ms"]
    return value / 1000 if value is not None else None


def series(cells: dict, workload: str, mode: str, measure: Callable[[dict], float | None]) -> list:
    return [measure(cells[workload, c, mode]) for c in CONCURRENCIES]


def set_workload_axis(ax, title: str):
    positions = range(len(CONCURRENCIES))
    ax.set_title(title, fontsize=12, fontweight="bold", color=INK, pad=11)
    ax.set_xticks(positions, CONCURRENCIES)
    ax.set_xlabel("Yêu cầu đồng thời", color=MUTED, labelpad=7)


def save(figure, output: Path, filename: str):
    figure.savefig(output / filename, dpi=200, facecolor="white")
    plt.close(figure)


def plot_latency(cells: dict, output: Path):
    figure, axes = figure_row(4, "Thời gian chờ kết quả tại máy gửi",
                              "p95 của các lượt thành công, đơn vị giây. Trục dọc theo từng tác vụ.")
    for ax, (workload, title) in zip(axes, WORKLOADS.items()):
        set_workload_axis(ax, title)
        ax.axhline(10, color=MUTED, linewidth=1, linestyle="--")
        top = 10.0
        for mode, offset in zip(MODES, (-0.20, 0.20)):
            for index, value in enumerate(series(cells, workload, mode, p95_seconds)):
                x = index + offset
                if value is not None:
                    ax.bar(x, value, width=0.34, color=COLORS[mode])
                    top = max(top, value)
                ax.annotate(decimal(value) if value is not None else "–", (x, value or 0),
                            xytext=(0, 4), textcoords="offset points", ha="center", fontsize=8, color=INK)
        ax.set_xlim(-0.5, 2.5)
        ax.set_ylim(0, top * 1.21)
    markers = [Patch(color=COLORS[mode], label=mode.capitalize()) for mode in MODES]
    markers.append(Line2D([], [], color=MUTED, linestyle="--", label="Mốc 10 giây"))
    figure.legend(handles=markers, loc="lower center", ncol=3, frameon=False, bbox_to_anchor=(0.5, 0.03))
    save(figure, output, "01_latency_p95_sync_vs_async.png")


def plot_throughput(cells: dict, output: Path):
    figure, axes = figure_row(4, "Thông lượng tại máy gửi",
                              "Số yêu cầu hoàn tất thành công mỗi giây. Trục dọc theo từng tác vụ.")
    for ax, (workload, title) in zip(axes, WORKLOADS.items()):
        set_workload_axis(ax, title)
        top = 0
        for mode in MODES:
            values = series(cells, workload, mode, lambda cell: cell["throughput_rps"])
            ax.plot(range(len(values)), values, color=COLORS[mode], marker="o", linewidth=2, label=mode.capitalize())
            top = max(top, *values)
        ax.set_ylim(0, max(0.1, top * 1.20))
    figure.legend(*axes[0].get_legend_handles_labels(), loc="lower center", ncol=2,
                  frameon=False, bbox_to_anchor=(0.5, 0.03))
    save(figure, output, "02_throughput_concurrency.png")


def plot_breakdown(cells: dict, output: Path):
    figure, axes = figure_row(2, "Các phần thời gian của lượt đo ở vị trí p50",
                              "Thời gian tại máy gửi, đơn vị giây. Các phần trong một cột đến từ cùng một lượt đo.")
    groups = {"sync": ("db_ms", "pipeline_ms", "other_ms"), "async": ("queue_wait_ms", "processing_ms", "other_ms")}
    positions = range(len(CONCURRENCIES) * len(MODES))
    for ax, workload in zip(axes, ("typical", "long")):
        labels = []
        top = 0
        for index, (c, mode) in enumerate((c, mode) for c in CONCURRENCIES for mode in MODES):
            labels.append(f"{mode.capitalize()}\n{c}")
            parts = cells[workload, c, mode].get("breakdown_p50")
            if parts is None:
                ax.text(index, 0, "–", ha="center", va="bottom", color=MUTED)
                continue
            bottom = 0
            for key, color in zip(groups[mode], STAGE_COLORS):
                value = parts[key] / 1000
                ax.bar(index, value, width=0.65, bottom=bottom, color=color)
                bottom += value
            top = max(top, bottom)
            ax.annotate(decimal(bottom), (index, bottom), xytext=(0, 4), textcoords="offset points",
                        ha="center", fontsize=9, color=INK)
        ax.set_xticks(positions, labels)
        ax.set_title(WORKLOADS[workload], fontsize=12, fontweight="bold", color=INK, pad=11)
        ax.set_ylim(0, max(0.1, top * 1.18))
        ax.set_xlabel("Yêu cầu đồng thời", color=MUTED, labelpad=4)
    legend = [
        Patch(color=color, label=label) for color, label in zip(
            STAGE_COLORS, ("Đọc dữ liệu / Chờ hàng", "Suy luận / Xử lý", "Phần còn lại")
        )
    ]
    figure.legend(handles=legend, loc="lower center", ncol=3, frameon=False, bbox_to_anchor=(0.5, 0.015))
    save(figure, output, "03_stage_breakdown_sync_vs_async.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", type=Path)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports/cp3/charts")
    args = parser.parse_args()
    try:
        cells = read_cells(args.benchmark)
        for cell in cells.values():
            values = (p95_seconds(cell), cell["throughput_rps"])
            if any(value is not None and (not math.isfinite(value) or value < 0) for value in values):
                raise ValueError("Thời gian và thông lượng phải hữu hạn và không âm.")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    plot_latency(cells, args.output_dir)
    plot_throughput(cells, args.output_dir)
    if any("breakdown_p50" in cell for cell in cells.values()):
        plot_breakdown(cells, args.output_dir)
    else:
        print("Đã vẽ biểu đồ 01 và 02. Tệp tổng hợp cũ thiếu số đo từng lượt cho biểu đồ 03.")


if __name__ == "__main__":
    main()
