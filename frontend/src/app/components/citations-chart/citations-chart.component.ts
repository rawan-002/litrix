// The one shared "Citations over Time" chart. Every dashboard used to
// hand-roll its own SVG, so the trend looked slightly different on each
// page; this is the single area/line version they all render now.
// Renders just the chart body (no title), owns its hover state, scales to
// the host width: <app-citations-chart [series]="citationsByYear" [height]="200" />.
import { Component, computed, input, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { CHART_WIDTH, ChartWidthDirective } from '../../shared/chart-width/chart-width.directive';
import { EmptyComponent } from '../../shared/load-state/load-state.component';

export interface YearCitations {
  year: number;
  citations: number;
}

interface ChartPoint { x: number; y: number; year: number; value: number; label: LabelPlace; }
interface XY { x: number; y: number; }
interface LabelPlace extends XY { anchor: 'start' | 'middle' | 'end'; }

/** Does the segment a-b pass through the box? Sampled, which is enough for a label. */
function crosses(a: XY, b: XY, box: { x1: number; x2: number; y1: number; y2: number }): boolean {
  for (let i = 0; i <= 60; i++) {
    const x = a.x + (b.x - a.x) * i / 60, y = a.y + (b.y - a.y) * i / 60;
    if (x > box.x1 && x < box.x2 && y > box.y1 && y < box.y2) return true;
  }
  return false;
}

/** Where a value can be read: above the point, else below it, else beside the last one. */
export function placeLabel(points: XY[], i: number, text: string, floor: number): LabelPlace {
  const p = points[i], width = text.length * 7 + 6;
  const places: LabelPlace[] = [{ x: p.x, y: p.y - 10, anchor: 'middle' }];
  if (p.y + 19 < floor) places.push({ x: p.x, y: p.y + 18, anchor: 'middle' });
  if (i === points.length - 1) places.push({ x: p.x + 8, y: p.y + 3, anchor: 'start' });
  return places.find(at => {
    const x1 = at.anchor === 'middle' ? at.x - width / 2 : at.x;
    const box = { x1, x2: x1 + width, y1: at.y - 9, y2: at.y + 2 };
    return ![points[i - 1], points[i + 1]].some(q => q && crosses(p, q, box));
  }) ?? places[0];
}

@Component({
  selector: 'app-citations-chart',
  standalone: true,
  imports: [ChartWidthDirective, EmptyComponent, CommonModule],
  template: `
    @if (geometry(); as c) {
      <div (chartWidth)="width.set($event)"><svg [attr.viewBox]="'0 0 ' + c.W + ' ' + c.H"
           class="w-full h-auto select-none" preserveAspectRatio="xMidYMid meet"
           (mouseleave)="hovered.set(null)">

        <defs>
          <linearGradient [attr.id]="gradId" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%"   stop-color="#1c1917" stop-opacity="0.20" />
            <stop offset="100%" stop-color="#1c1917" stop-opacity="0.02" />
          </linearGradient>
        </defs>

        @for (yl of c.yLabels; track yl.v) {
          <text [attr.x]="c.padding.left - 8" [attr.y]="yl.y + 4"
                text-anchor="end" class="text-[11px] fill-ink-500">
            {{ yl.v }}
          </text>
          <line [attr.x1]="c.padding.left" [attr.x2]="c.W - c.padding.right"
                [attr.y1]="yl.y" [attr.y2]="yl.y"
                stroke="#f5f5f4" stroke-width="1" />
        }

        <path [attr.d]="c.areaPath" [attr.fill]="'url(#' + gradId + ')'" />
        <path [attr.d]="c.solidPath"
              fill="none" stroke="#1c1917" stroke-width="2"
              stroke-linecap="round" stroke-linejoin="round" />
        @if (c.dashedPath) {
          <!-- Current (partial) year drawn dashed - data still updating. -->
          <path [attr.d]="c.dashedPath"
                fill="none" stroke="#1c1917" stroke-width="2" opacity="0.5"
                stroke-linecap="round" stroke-dasharray="3 4" />
        }

        @for (p of c.points; track p.year) {
          <g (mouseenter)="hovered.set(p)">
            <circle [attr.cx]="p.x" [attr.cy]="p.y" r="14" fill="transparent" />
            <circle [attr.cx]="p.x" [attr.cy]="p.y"
                    [attr.r]="hovered()?.year === p.year ? 6 : 4"
                    fill="white"
                    stroke="#1c1917" [class.stroke-accent]="hovered()?.year === p.year"
                    [attr.stroke-width]="hovered()?.year === p.year ? 3 : 2"
                    class="transition-all" />
            <text [attr.x]="p.label.x" [attr.y]="p.label.y"
                  [attr.text-anchor]="p.label.anchor"
                  paint-order="stroke" stroke="white" stroke-width="3" stroke-linejoin="round"
                  class="text-[11px] font-medium pointer-events-none transition-colors"
                  [class.fill-accent]="hovered()?.year === p.year"
                  [class.fill-ink-700]="!hovered() || hovered()?.year === p.year"
                  [class.fill-ink-500]="hovered() && hovered()?.year !== p.year">
              {{ p.value }}
            </text>
            <text [attr.x]="p.x" [attr.y]="c.H - c.padding.bottom + 16"
                  text-anchor="middle" class="text-[11px] fill-ink-500">
              {{ p.year }}
            </text>
          </g>
        }

        @if (hovered(); as h) {
          <g [attr.transform]="'translate(' + tip(h.x, 40, c.W - 40) + ',' + tip(h.y - 16, 28, c.H) + ')'"
             class="pointer-events-none">
            <rect x="-38" y="-26" width="76" height="22" rx="4" class="fill-accent" />
            <text text-anchor="middle" y="-11"
                  class="text-[11px] fill-white font-semibold">
              {{ h.year }} · {{ h.value }} cit.
            </text>
          </g>
        }
      </svg></div>
    } @else {
      <app-empty inline heading="No citations data" />
    }
  `,
})
export class CitationsChartComponent {
  /** `{ year, citations }` pairs, any order. */
  readonly series = input<YearCitations[]>([]);
  /** Chart height in SVG units (the width follows the host). */
  readonly height = input<number>(200);
  /** Clip years before this for a compact, recent-growth axis. */
  readonly floorYear = input<number>(2019);

  protected readonly width = signal(CHART_WIDTH);
  readonly hovered = signal<ChartPoint | null>(null);

  // Unique gradient id so two charts on the same page don't collide.
  readonly gradId = `citGrad_${Math.round(Math.random() * 1e6)}`;

  /** Keeps the hover box inside the chart. */
  tip(v: number, min: number, max: number): number {
    return Math.min(Math.max(v, min), max);
  }

  readonly geometry = computed(() => {
    const series = [...this.series()]
      .filter(s => s && s.year >= this.floorYear())
      .sort((a, b) => a.year - b.year);
    if (!series.length) return null;

    const W = this.width(), H = this.height(),
          padding = { top: 24, right: 34, bottom: 32, left: 36 };
    const innerW = W - padding.left - padding.right;
    const innerH = H - padding.top - padding.bottom;
    const max    = Math.max(...series.map(s => s.citations), 1);

    const xStep = series.length > 1 ? innerW / (series.length - 1) : 0;

    const at = series.map((s, i) => ({
      x: padding.left + i * xStep,
      y: padding.top + innerH - (s.citations / max) * innerH,
      year: s.year,
      value: s.citations,
    }));
    const points: ChartPoint[] = at.map((p, i) => ({
      ...p, label: placeLabel(at, i, String(p.value), padding.top + innerH),
    }));

    const toPath = (pts: ChartPoint[]) => pts
      .map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x.toFixed(1)},${p.y.toFixed(1)}`)
      .join(' ');
    const linePath = toPath(points);

    // The current year is still in progress, so its citation count is partial.
    // Draw that last segment dashed to signal "data still coming in" instead of
    // a misleading sharp drop to the present year.
    const currentYear = new Date().getFullYear();
    const lastIsPartial = points.length >= 2
      && points[points.length - 1].year === currentYear;
    const solidPath  = toPath(lastIsPartial ? points.slice(0, -1) : points);
    const dashedPath = lastIsPartial ? toPath(points.slice(-2)) : null;

    const baseline = padding.top + innerH;
    const first = points[0];
    const last  = points[points.length - 1];
    const areaPath =
      `${linePath} L ${last.x.toFixed(1)},${baseline} ` +
      `L ${first.x.toFixed(1)},${baseline} Z`;

    return {
      W, H, padding, points, linePath, solidPath, dashedPath, areaPath,
      yLabels: [
        { v: max,                              y: padding.top },
        { v: Math.max(1, Math.round(max / 2)), y: padding.top + innerH / 2 },
        { v: 0,                                y: padding.top + innerH },
      ],
    };
  });
}
