/** Shared equity curve chart using lightweight-charts LineSeries. */

import { useEffect, useRef } from "react";
import { createChart, LineSeries } from "lightweight-charts";
import type { IChartApi } from "lightweight-charts";
import type { EquityPoint } from "../types";
import { chartThemeOptions, watchChartTheme, type ChartDarkPalette } from "../lib/chartTheme";

// Transparent background in both themes (the card surface shows through);
// only the grid/text need theme colors — the grid used to be white-alpha,
// which vanished on a light background.
const EQUITY_DARK: ChartDarkPalette = {
  background: "transparent",
  textColor: "#64748b",
  gridColor: "rgba(255,255,255,0.03)",
  borderColor: "transparent",
};
const EQUITY_THEME_OPTS = { transparentBg: true, scales: false } as const;

interface Props {
  data: EquityPoint[];
  height?: number;
  lineColor?: string;
}

export default function EquityCurve({ data, height = 200, lineColor = "#22c55e" }: Props) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);

  useEffect(() => {
    if (!containerRef.current) return;

    const themeOpts = chartThemeOptions(EQUITY_DARK, EQUITY_THEME_OPTS);
    const chart = createChart(containerRef.current, {
      layout: themeOpts.layout,
      grid: themeOpts.grid,
      width: containerRef.current.clientWidth,
      height,
      rightPriceScale: { borderColor: "transparent" },
      timeScale: { borderColor: "transparent" },
    });

    chartRef.current = chart;
    const unwatchTheme = watchChartTheme(chart, EQUITY_DARK, EQUITY_THEME_OPTS);

    const handleResize = () => {
      if (containerRef.current) {
        chart.applyOptions({ width: containerRef.current.clientWidth });
      }
    };
    window.addEventListener("resize", handleResize);

    return () => {
      unwatchTheme();
      window.removeEventListener("resize", handleResize);
      chart.remove();
    };
  }, [height]);

  useEffect(() => {
    if (!chartRef.current || !data.length) return;

    // Remove previous series by recreating
    const chart = chartRef.current;

    const series = chart.addSeries(LineSeries, {
      color: lineColor,
      lineWidth: 2,
      crosshairMarkerVisible: true,
      priceFormat: { type: "custom", formatter: (v: number) => `$${v.toFixed(0)}` },
    });

    // Deduplicate: keep last point per date
    const seen = new Map<string, number>();
    const deduped: Array<{ time: string; value: number }> = [];
    for (const p of data) {
      const t = p.date as string;
      if (seen.has(t)) {
        deduped[seen.get(t)!] = { time: t, value: p.pnl };
      } else {
        seen.set(t, deduped.length);
        deduped.push({ time: t, value: p.pnl });
      }
    }

    // Sort ascending — Lightweight Charts requires asc order
    deduped.sort((a, b) => a.time.localeCompare(b.time));

    series.setData(deduped as any);

    // Zero line
    series.createPriceLine({
      price: 0,
      color: "#475569",
      lineWidth: 1,
      lineStyle: 2,
      axisLabelVisible: false,
      title: "",
    });

    chart.timeScale().fitContent();

    return () => {
      try { chart.removeSeries(series); } catch { /* already removed */ }
    };
  }, [data, lineColor]);

  return <div ref={containerRef} className="w-full rounded-lg" />;
}
