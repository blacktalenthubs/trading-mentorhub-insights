/** Chart theme bridge for lightweight-charts.
 *
 *  The app theme is a `light` class on <html> + CSS variables, so DOM
 *  components re-theme for free — but lightweight-charts renders to canvas
 *  with colors baked in at createChart() time. Before this helper, charts
 *  read the theme once at creation (or hardcoded a dark background), so
 *  toggling Dark → Light left the chart area dark (Victor, 2026-11-29).
 *
 *  Usage: build the creation options from chartThemeOptions(darkPalette),
 *  then call watchChartTheme(chart, darkPalette) and invoke the returned
 *  function in the creation effect's cleanup — it reapplies the themed
 *  colors whenever the <html> class flips, whichever surface toggled it
 *  (Trading top bar, Settings → Appearance).
 */

import { ColorType, type IChartApi } from "lightweight-charts";

/** The colors a chart was designed with for dark mode. Light-mode colors
 *  are derived (white background, slate text/grid) so every chart shares
 *  one light look. */
export interface ChartDarkPalette {
  background: string;
  textColor: string;
  gridColor: string;
  borderColor: string;
}

export interface ChartThemeOpts {
  /** Keep a transparent background in both themes (EquityCurve). */
  transparentBg?: boolean;
  /** Also theme the price/time scale border colors. Off for charts that
   *  manage their own scale borders (EquityCurve sets them transparent). */
  scales?: boolean;
}

export function isLightTheme(): boolean {
  return (
    typeof document !== "undefined" &&
    document.documentElement.classList.contains("light")
  );
}

const LIGHT_GRID = "rgba(100, 116, 139, 0.14)";
const LIGHT_BORDER = "rgba(100, 116, 139, 0.3)";
const LIGHT_TEXT = "#64748b";

export function chartThemeOptions(dark: ChartDarkPalette, opts?: ChartThemeOpts) {
  const light = isLightTheme();
  const scales = opts?.scales !== false;
  return {
    layout: {
      background: opts?.transparentBg
        ? { type: ColorType.Solid, color: "transparent" as const }
        : {
            type: ColorType.Solid,
            color: light ? "#ffffff" : dark.background,
          },
      textColor: light ? LIGHT_TEXT : dark.textColor,
    },
    grid: {
      vertLines: { color: light ? LIGHT_GRID : dark.gridColor },
      horzLines: { color: light ? LIGHT_GRID : dark.gridColor },
    },
    // Empty objects (a no-op for applyOptions) when the caller manages its
    // own scale borders.
    rightPriceScale: scales
      ? { borderColor: light ? LIGHT_BORDER : dark.borderColor }
      : {},
    timeScale: scales
      ? { borderColor: light ? LIGHT_BORDER : dark.borderColor }
      : {},
  };
}

/** Reapply themed colors to a live chart whenever the app theme toggles.
 *  Returns the disconnect function for the creation effect's cleanup. */
export function watchChartTheme(
  chart: IChartApi,
  dark: ChartDarkPalette,
  opts?: ChartThemeOpts,
): () => void {
  if (typeof document === "undefined") return () => {};
  const obs = new MutationObserver(() => {
    chart.applyOptions(chartThemeOptions(dark, opts));
  });
  obs.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["class"],
  });
  return () => obs.disconnect();
}
