/** Volume Profile histogram — a lightweight-charts series primitive that
 *  draws the profile's price rows as horizontal bars anchored to the right
 *  edge of the chart pane (TradingView-style): value-area rows in blue, rows
 *  outside the value area in muted slate, the POC row in amber. HVN node
 *  rows draw in a saturated violet and LVN node rows pale with a hollow
 *  outline, so the nodes read at a glance inside the histogram.
 *
 *  Colors are chosen at draw time from the app theme (lib/chartTheme's
 *  isLightTheme), and the chart repaints primitives whenever the theme
 *  watcher reapplies chart options — so the histogram follows Dark/Light
 *  toggles like the rest of the chart (the #1758 fix).
 */

import type {
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesAttachedParameter,
} from "lightweight-charts";
import { isLightTheme } from "./chartTheme";
import type { VolumeProfileResult } from "./volumeProfile";

type DrawTarget = Parameters<IPrimitivePaneRenderer["draw"]>[0];

interface VPState {
  profile: VolumeProfileResult;
  maxVolume: number;
}

class VolumeProfileRenderer implements IPrimitivePaneRenderer {
  private _prim: VolumeProfilePrimitive;
  constructor(prim: VolumeProfilePrimitive) {
    this._prim = prim;
  }

  draw(target: DrawTarget): void {
    const state = this._prim.state;
    const series = this._prim.seriesApi;
    if (!state || !series) return;
    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      const { width, height } = mediaSize;
      if (width <= 0 || height <= 0) return;
      const p = state.profile;
      const light = isLightTheme();
      const maxBar = Math.min(width * 0.22, 260);
      const vaColor = light ? "rgba(41, 98, 255, 0.40)" : "rgba(41, 98, 255, 0.48)";
      const outColor = light ? "rgba(100, 116, 139, 0.25)" : "rgba(100, 116, 139, 0.33)";
      const pocColor = light ? "rgba(217, 119, 6, 0.80)" : "rgba(245, 158, 11, 0.85)";
      const hvnColor = light ? "rgba(147, 51, 234, 0.78)" : "rgba(168, 85, 247, 0.88)";
      const lvnFill = light ? "rgba(100, 116, 139, 0.10)" : "rgba(148, 163, 184, 0.10)";
      const lvnEdge = light ? "rgba(100, 116, 139, 0.55)" : "rgba(148, 163, 184, 0.65)";
      const hvnRows = new Set(p.hvns.map((n) => n.index));
      const lvnRows = new Set(p.lvns.map((n) => n.index));
      for (let k = 0; k < p.rows.length; k++) {
        const v = p.rows[k];
        if (!(v > 0)) continue;
        const yTop = series.priceToCoordinate(p.lo + (k + 1) * p.rowSize);
        const yBot = series.priceToCoordinate(p.lo + k * p.rowSize);
        if (yTop == null || yBot == null) continue;
        const y = Math.min(yTop, yBot);
        const h = Math.max(1, Math.abs(yBot - yTop) - 1);
        if (y + h < 0 || y > height) continue;
        const w = Math.max(1, (v / state.maxVolume) * maxBar);
        if (lvnRows.has(k)) {
          // LVN — pale fill with a hollow outline.
          ctx.fillStyle = lvnFill;
          ctx.fillRect(width - w, y, w, h);
          ctx.strokeStyle = lvnEdge;
          ctx.lineWidth = 1;
          ctx.strokeRect(width - w + 0.5, y + 0.5, w - 1, h - 1);
          continue;
        }
        ctx.fillStyle =
          k === p.pocIndex
            ? pocColor
            : hvnRows.has(k)
              ? hvnColor
              : k >= p.valIndex && k <= p.vahIndex
                ? vaColor
                : outColor;
        ctx.fillRect(width - w, y, w, h);
      }
    });
  }
}

class VolumeProfilePaneView implements IPrimitivePaneView {
  private _renderer: VolumeProfileRenderer;
  constructor(prim: VolumeProfilePrimitive) {
    this._renderer = new VolumeProfileRenderer(prim);
  }
  zOrder(): "normal" {
    return "normal";
  }
  renderer(): IPrimitivePaneRenderer {
    return this._renderer;
  }
}

export class VolumeProfilePrimitive implements ISeriesPrimitive {
  private _series: ISeriesApi<"Candlestick"> | null = null;
  private _requestUpdate: (() => void) | null = null;
  private _view = new VolumeProfilePaneView(this);
  state: VPState | null = null;

  attached(param: SeriesAttachedParameter): void {
    this._series = param.series as ISeriesApi<"Candlestick">;
    this._requestUpdate = param.requestUpdate;
  }

  detached(): void {
    this._series = null;
    this._requestUpdate = null;
  }

  get seriesApi(): ISeriesApi<"Candlestick"> | null {
    return this._series;
  }

  /** Replace the profile (null hides the histogram) and repaint. */
  setProfile(profile: VolumeProfileResult | null): void {
    this.state = profile
      ? { profile, maxVolume: Math.max(...profile.rows) }
      : null;
    this._requestUpdate?.();
  }

  paneViews(): readonly IPrimitivePaneView[] {
    return [this._view];
  }

  updateAllViews(): void {}
}
