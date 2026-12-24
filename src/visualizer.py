"""
可视化模块 - Visualizer

根据查询结果自动选择合适的图表类型并生成图表。
支持柱状图、折线图、饼图、散点图。
"""

import os
import re
import logging
from pathlib import Path
from typing import Optional
import pandas as pd
import matplotlib
matplotlib.use("Agg")  # 非交互式后端，适合保存文件
import matplotlib.pyplot as plt

logger = logging.getLogger(__name__)

# 中文显示支持
plt.rcParams["font.sans-serif"] = ["SimHei", "Microsoft YaHei", "Arial Unicode MS", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

_TEMPORAL_STR_PATTERNS = (
    re.compile(r"^\d{4}-\d{2}$"),
    re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$"),
    re.compile(r"^\d{4}/Q[1-4]$"),
    re.compile(r"^\d{4}-W\d{2}$"),
)


class Visualizer:
    """自动可视化：根据数据特征选择图表"""

    def __init__(self, output_dir: str = "output"):
        self.output_dir = output_dir
        Path(output_dir).mkdir(parents=True, exist_ok=True)

    def auto_visualize(
        self,
        df: pd.DataFrame,
        title: str = "查询结果",
        save: bool = True,
    ) -> Optional[str]:
        """
        根据数据特征自动选择图表类型

        策略:
        - 1列分类 + 1列数值 -> 柱状图
        - 1列日期 + 1列数值 -> 折线图
        - 1列分类（少量） -> 饼图
        - 2列数值 -> 散点图
        - 其他 -> 表格输出

        Returns:
            保存的文件路径，或 None
        """
        if df is None or len(df) == 0:
            logger.warning("数据为空，无法生成图表")
            return None

        chart_type = self._detect_chart_type(df)

        if chart_type == "bar":
            return self.bar_chart(df, title, save)
        elif chart_type == "line":
            return self.line_chart(df, title, save)
        elif chart_type == "pie":
            return self.pie_chart(df, title, save)
        elif chart_type == "scatter":
            return self.scatter_plot(df, title, save)
        else:
            logger.warning("数据特征不适合自动生成图表（%s列），建议查看表格数据", len(df.columns))
            return None

    def _detect_chart_type(self, df: pd.DataFrame) -> str:
        """根据列数和数据类型推断图表类型"""
        return self.detect_chart_type(df)

    @classmethod
    def _is_temporal_series(cls, series: pd.Series) -> bool:
        """识别 datetime64 列或标准时间字符串序列（OPT-05 修复 SQLite 日期趋势被判柱状图问题）。"""
        if pd.api.types.is_datetime64_any_dtype(series):
            return True
        if cls._is_numeric(series):
            return False

        non_null = series.dropna().astype(str).str.strip()
        if non_null.nunique() < 2:
            return False

        samples = non_null.iloc[:100]
        return bool(
            len(samples) > 0
            and all(any(pat.match(val) for pat in _TEMPORAL_STR_PATTERNS) for val in samples)
        )

    @classmethod
    def detect_chart_type(cls, df: pd.DataFrame) -> str:
        """根据列数和数据类型推断图表类型，供非绘图调用方复用。"""
        if df is None or len(df.columns) == 0:
            return "table"

        num_cols = len(df.columns)

        if num_cols == 2:
            col1, col2 = df.columns[0], df.columns[1]

            # 日期/时间序列 + 数值 -> 折线图
            if cls._is_temporal_series(df[col1]) and cls._is_numeric(df[col2]):
                return "line"

            # 分类 + 数值 -> 柱状图
            if not cls._is_numeric(df[col1]) and cls._is_numeric(df[col2]):
                if len(df) <= 30:  # 类别太多柱状图不好看
                    return "bar"

            # 数值 + 数值 -> 散点图
            if cls._is_numeric(df[col1]) and cls._is_numeric(df[col2]):
                return "scatter"

        if num_cols == 1:
            col = df.columns[0]
            if not cls._is_numeric(df[col]) and len(df) <= 10:
                return "pie"

        # 多列：首列为时间且存在数值列 -> 多系列折线图；首列非数值且存在数值列（<=30行）-> 分组柱状图
        if num_cols > 2:
            col1 = df.columns[0]
            has_numeric = any(cls._is_numeric(df.iloc[:, idx]) for idx in range(1, num_cols))
            if has_numeric and cls._is_temporal_series(df[col1]):
                return "line"
            if has_numeric and not cls._is_numeric(df[col1]) and len(df) <= 30:
                return "bar"

        return "table"

    @staticmethod
    def _is_numeric(series) -> bool:
        """判断是否为数值类型"""
        return pd.api.types.is_numeric_dtype(series)

    def bar_chart(self, df: pd.DataFrame, title: str, save: bool = True) -> Optional[str]:
        """生成柱状图"""
        fig, ax = plt.subplots(figsize=(10, 6))

        x_col = df.columns[0]
        y_cols = [c for c in df.columns[1:] if self._is_numeric(df[c])]

        if not y_cols:
            # 单列：计数柱状图
            df.set_index(x_col).plot(kind="bar", ax=ax, color="#378ADD", edgecolor="#185FA5")
        else:
            df.plot(x=x_col, y=y_cols, kind="bar", ax=ax, edgecolor="white", width=0.7)

        ax.set_title(title, fontsize=14, fontweight="medium", pad=15)
        ax.set_xlabel(x_col, fontsize=12)
        ax.set_ylabel("数值", fontsize=12)
        ax.legend(fontsize=10)
        plt.xticks(rotation=30, ha="right")
        plt.tight_layout()

        return self._save_or_show(fig, title, save)

    def line_chart(self, df: pd.DataFrame, title: str, save: bool = True) -> Optional[str]:
        """生成折线图"""
        fig, ax = plt.subplots(figsize=(10, 6))

        x_col = df.columns[0]
        y_cols = [c for c in df.columns[1:] if self._is_numeric(df[c])]

        x_series = df[x_col]
        if pd.api.types.is_datetime64_any_dtype(x_series):
            non_null_dt = x_series.dropna()
            has_time = bool(
                len(non_null_dt) > 0
                and (
                    (non_null_dt.dt.hour != 0).any()
                    or (non_null_dt.dt.minute != 0).any()
                    or (non_null_dt.dt.second != 0).any()
                )
            )
            dt_fmt = "%Y-%m-%d %H:%M" if has_time else "%Y-%m-%d"
            x_labels = x_series.dt.strftime(dt_fmt).fillna("").tolist()
            x_positions = list(range(len(x_labels)))
            for y_col in y_cols:
                ax.plot(x_positions, df[y_col], marker="o", markersize=4, linewidth=2, label=y_col)
            if len(df) > 12:
                step = max(1, len(df) // 10)
                indices = list(range(0, len(df), step))
            else:
                indices = x_positions
            ax.set_xticks(indices)
            ax.set_xticklabels([x_labels[i] for i in indices])
        else:
            for y_col in y_cols:
                ax.plot(x_series, df[y_col], marker="o", markersize=4, linewidth=2, label=y_col)
            if len(df) > 12:
                step = max(1, len(df) // 10)
                indices = list(range(0, len(df), step))
                ax.set_xticks(indices)
                ax.set_xticklabels([str(x_series.iloc[i]) for i in indices])

        ax.set_title(title, fontsize=14, fontweight="medium", pad=15)
        ax.set_xlabel(x_col, fontsize=12)
        ax.set_ylabel("数值", fontsize=12)
        ax.legend(fontsize=10)
        ax.grid(True, alpha=0.3, linestyle="--")
        plt.xticks(rotation=30, ha="right")
        plt.tight_layout()

        return self._save_or_show(fig, title, save)

    def pie_chart(self, df: pd.DataFrame, title: str, save: bool = True) -> Optional[str]:
        """生成饼图"""
        fig, ax = plt.subplots(figsize=(8, 8))

        col = df.columns[0]
        counts = df[col].value_counts()

        colors = ["#378ADD", "#1D9E75", "#D85A30", "#534AB7", "#EF9F27", "#D4537E", "#639922"]
        ax.pie(
            counts.values,
            labels=counts.index,
            autopct="%1.1f%%",
            startangle=90,
            colors=colors[: len(counts)],
            textprops={"fontsize": 11},
        )
        ax.set_title(title, fontsize=14, fontweight="medium", pad=15)

        return self._save_or_show(fig, title, save)

    def scatter_plot(self, df: pd.DataFrame, title: str, save: bool = True) -> Optional[str]:
        """生成散点图"""
        fig, ax = plt.subplots(figsize=(10, 6))

        x_col, y_col = df.columns[0], df.columns[1]
        ax.scatter(df[x_col], df[y_col], alpha=0.6, s=30, color="#378ADD", edgecolors="#185FA5")

        ax.set_title(title, fontsize=14, fontweight="medium", pad=15)
        ax.set_xlabel(x_col, fontsize=12)
        ax.set_ylabel(y_col, fontsize=12)
        ax.grid(True, alpha=0.3, linestyle="--")
        plt.tight_layout()

        return self._save_or_show(fig, title, save)

    def _save_or_show(self, fig, title: str, save: bool) -> Optional[str]:
        """保存图表或显示"""
        if save:
            # 文件名：标题转安全格式 + 时间戳
            safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in title)[:50]
            import time
            filepath = os.path.join(self.output_dir, f"{safe_name}_{int(time.time())}.png")
            fig.savefig(filepath, dpi=150, bbox_inches="tight", facecolor="white")
            plt.close(fig)
            logger.debug("图表已保存: %s", filepath)
            return filepath
        else:
            plt.show()
            return None
