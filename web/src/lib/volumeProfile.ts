/** Volume Profile math — a faithful port of the Python VP map behind
 *  Victor's signal stack (manipulation-poller/scan_vp_combined.py `profile()`,
 *  which itself replicates his TradingView "Volume Profile — Weekly + Daily"
 *  Pine and was verified to the cent against his chart, 2026-11-27).
 *
 *  Construction (do not "improve" — parity with the signal stack is the point):
 *   - 35 price rows across the window's high-low range.
 *   - Each bar's volume is distributed across the rows it spans in proportion
 *     to the price overlap between the bar's [low, high] and each row
 *     ("overlap distribution" — NOT an equal split per row).
 *   - POC = the highest-volume row, priced at the row center.
 *   - Value area = 70%, grown from the POC TWO rows at a time: compare the
 *     next two rows up vs the next two rows down, take the heavier side
 *     (ties go up), until the accumulated volume reaches 70% of total.
 *   - VAH = top edge of the highest value-area row; VAL = bottom edge of the
 *     lowest value-area row.
 *
 *  Windows (mirroring vp_signal_watch.day_maps_timeframe):
 *   - Daily chart: the last 150 daily bars, including the latest session.
 *   - Weekly chart: the last 150 COMPLETED weeks (the current week's bar is
 *     still forming and is excluded).
 *
 *  Nodes (same Python rule — a node is named only when it qualifies):
 *   - Interior rows only (rows 1..33; the two edge rows never qualify), and
 *     the POC row itself is excluded.
 *   - HVN: a local peak — row volume >= both neighbours — at >= 55% of the
 *     POC row's volume.
 *   - LVN: a local valley — row volume <= both neighbours — at <= 25% of
 *     the POC row's volume, and > 0 (an empty row is not a valley).
 *   - Nodes are single rows priced at the row center (no zone merging).
 */

export interface VPBar {
  high: number;
  low: number;
  volume: number;
}

export interface VPNode {
  /** Row index (0 = lowest price row). */
  index: number;
  /** Row-center price — the node's level. */
  price: number;
}

export interface VolumeProfileResult {
  /** Volume per row, index 0 = lowest price row. */
  rows: number[];
  /** Bottom price of row 0 (the window's low). */
  lo: number;
  /** Row height in price units. */
  rowSize: number;
  pocIndex: number;
  /** Highest value-area row index. */
  vahIndex: number;
  /** Lowest value-area row index. */
  valIndex: number;
  poc: number;
  vah: number;
  val: number;
  /** High-volume nodes (local peaks >= 55% of the POC row), price ascending. */
  hvns: VPNode[];
  /** Low-volume nodes (local valleys <= 25% of the POC row, > 0), price ascending. */
  lvns: VPNode[];
  totalVolume: number;
}

export const VP_ROWS = 35;
export const VP_VA_PCT = 70;
export const VP_HVN_PCT = 55;
export const VP_LVN_PCT = 25;
export const VP_DAILY_BARS = 150;
export const VP_WEEKLY_BARS = 150;

export function computeVolumeProfile(bars: VPBar[]): VolumeProfileResult | null {
  if (bars.length < 2) return null;
  let hi = -Infinity;
  let lo = Infinity;
  for (const b of bars) {
    if (b.high > hi) hi = b.high;
    if (b.low < lo) lo = b.low;
  }
  const rng = hi - lo;
  if (!(rng > 0)) return null;
  const bs = rng / VP_ROWS;
  const vol = new Array<number>(VP_ROWS).fill(0);
  for (const b of bars) {
    const bv = b.volume || 0;
    if (bv === 0) continue;
    let loI = Math.floor((b.low - lo) / bs);
    let hiI = Math.floor((b.high - lo) / bs);
    loI = Math.max(0, Math.min(VP_ROWS - 1, loI));
    hiI = Math.max(0, Math.min(VP_ROWS - 1, hiI));
    if (b.high <= b.low) {
      vol[loI] += bv;
      continue;
    }
    for (let k = loI; k <= hiI; k++) {
      const ov = Math.min(b.high, lo + (k + 1) * bs) - Math.max(b.low, lo + k * bs);
      if (ov > 0) vol[k] += (bv * ov) / (b.high - b.low);
    }
  }
  const total = vol.reduce((a, c) => a + c, 0);
  if (!(total > 0)) return null;

  // POC — first row wins ties, matching Python's max().
  let poc = 0;
  for (let k = 1; k < VP_ROWS; k++) if (vol[k] > vol[poc]) poc = k;

  // Value area — two-row growth from the POC toward the heavier side.
  let vaVol = vol[poc];
  let up = poc;
  let dn = poc;
  const target = (total * VP_VA_PCT) / 100;
  while (vaVol < target) {
    const upN = Math.min(2, VP_ROWS - 1 - up);
    const dnN = Math.min(2, dn);
    if (upN <= 0 && dnN <= 0) break;
    let upS = 0;
    let dnS = 0;
    for (let j = 1; j <= upN; j++) upS += vol[up + j];
    for (let j = 1; j <= dnN; j++) dnS += vol[dn - j];
    if (upN > 0 && (dnN <= 0 || upS >= dnS)) {
      for (let j = 1; j <= upN; j++) {
        up += 1;
        vaVol += vol[up];
      }
    } else {
      for (let j = 1; j <= dnN; j++) {
        dn -= 1;
        vaVol += vol[dn];
      }
    }
  }

  // Nodes — the Python map's qualification, mirrored exactly: interior
  // rows only, POC row excluded, local peak >= 55% of the POC row = HVN,
  // local valley <= 25% (and > 0) = LVN. Single rows at the row center.
  const maxV = vol[poc];
  const hvns: VPNode[] = [];
  const lvns: VPNode[] = [];
  for (let k = 1; k < VP_ROWS - 1; k++) {
    if (k === poc) continue;
    const price = lo + (k + 0.5) * bs;
    if (
      vol[k] >= vol[k - 1] &&
      vol[k] >= vol[k + 1] &&
      vol[k] >= (maxV * VP_HVN_PCT) / 100
    ) {
      hvns.push({ index: k, price });
    } else if (
      vol[k] <= vol[k - 1] &&
      vol[k] <= vol[k + 1] &&
      vol[k] <= (maxV * VP_LVN_PCT) / 100 &&
      vol[k] > 0
    ) {
      lvns.push({ index: k, price });
    }
  }

  return {
    rows: vol,
    lo,
    rowSize: bs,
    pocIndex: poc,
    vahIndex: up,
    valIndex: dn,
    poc: lo + (poc + 0.5) * bs,
    vah: lo + (up + 1) * bs,
    val: lo + dn * bs,
    hvns,
    lvns,
    totalVolume: total,
  };
}

/** Monday (YYYY-MM-DD) of the week containing a YYYY-MM-DD date. Pure UTC
 *  date math so the answer never drifts with the viewer's timezone. */
export function mondayOf(dateStr: string): string {
  const [y, m, d] = dateStr.split("-").map(Number);
  const t = Date.UTC(y, (m ?? 1) - 1, d ?? 1);
  const dow = (new Date(t).getUTCDay() + 6) % 7; // Monday = 0
  const mon = new Date(t - dow * 86_400_000);
  const mm = String(mon.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(mon.getUTCDate()).padStart(2, "0");
  return `${mon.getUTCFullYear()}-${mm}-${dd}`;
}

/** The current week's Monday in America/New_York — the market's week. A week
 *  counts as completed only once its Monday is before this one. */
export function currentWeekMondayET(now: Date = new Date()): string {
  const et = new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/New_York",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(now);
  return mondayOf(et);
}

/** The weekly-profile window: bars from completed weeks only, last `count`.
 *  Mirrors the Python map, which builds the weekly profile from the last 150
 *  completed weeks (locked at the prior Friday close). */
export function completedWeekBars<T extends { date: string }>(
  bars: T[],
  count: number = VP_WEEKLY_BARS,
  now: Date = new Date(),
): T[] {
  const cur = currentWeekMondayET(now);
  return bars.filter((b) => mondayOf(b.date) < cur).slice(-count);
}
