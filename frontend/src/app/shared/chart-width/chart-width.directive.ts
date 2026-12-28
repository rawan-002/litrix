import { Directive, ElementRef, OnDestroy, OnInit, inject, output } from '@angular/core';

/** The width a chart is drawn for before its place on the page is known. */
export const CHART_WIDTH = 500;
const SMALLEST = 270;

/**
 * Tells a chart how wide its place is. A chart drawn for a narrow place keeps
 * its text readable and shows every year; one that is only scaled down does not.
 */
@Directive({ selector: '[chartWidth]', standalone: true })
export class ChartWidthDirective implements OnInit, OnDestroy {
  readonly chartWidth = output<number>();
  private readonly host = inject<ElementRef<HTMLElement>>(ElementRef).nativeElement;
  private observer?: ResizeObserver;

  ngOnInit(): void {
    if (typeof ResizeObserver === 'undefined') return;
    this.observer = new ResizeObserver(([entry]) => {
      const width = Math.floor(entry.contentRect.width);
      if (width) this.chartWidth.emit(Math.min(CHART_WIDTH, Math.max(SMALLEST, width)));
    });
    this.observer.observe(this.host);
  }

  ngOnDestroy(): void { this.observer?.disconnect(); }
}
