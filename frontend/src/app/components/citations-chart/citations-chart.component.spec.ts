import { TestBed } from '@angular/core/testing';
import { CitationsChartComponent } from './citations-chart.component';

describe('CitationsChartComponent labels', () => {
  function geometry(values: number[]) {
    const fixture = TestBed.createComponent(CitationsChartComponent);
    fixture.componentRef.setInput('series', values.map((citations, i) => ({ year: 2019 + i, citations })));
    return fixture.componentInstance.geometry()!;
  }

  it('keeps the highest value inside the chart', () => {
    const { points, W } = geometry([100, 400, 900, 1477]);
    for (const p of points) {
      expect(p.label.y - 9).toBeGreaterThanOrEqual(0);
      const width = String(p.value).length * 6;
      const right = p.label.anchor === 'start' ? p.label.x + width : p.label.x + width / 2;
      expect(right).toBeLessThanOrEqual(W);
    }
  });

  it('moves the last label off a line that falls steeply to it', () => {
    const rising = geometry([100, 400, 900]).points.at(-1)!;
    expect(rising.label.y).toBeLessThan(rising.y);
    const falling = geometry([100, 400, 500, 600, 700, 800, 1477, 260]).points.at(-1)!;
    expect(falling.label.y > falling.y || falling.label.x > falling.x).toBe(true);
    const zero = geometry([100, 400, 500, 600, 700, 800, 1477, 0]).points.at(-1)!;
    expect(zero.label.anchor).toBe('start');      // no room below: the years are there
  });
});
