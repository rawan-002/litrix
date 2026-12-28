import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { environment } from '../../../environments/environment';
import { WelcomeComponent } from './welcome.component';

describe('WelcomeComponent', () => {
  function open() {
    TestBed.configureTestingModule({
      imports: [WelcomeComponent],
      providers: [provideHttpClient(), provideHttpClientTesting(), provideRouter([])],
    });
    const fixture = TestBed.createComponent(WelcomeComponent);
    fixture.detectChanges();
    const request = TestBed.inject(HttpTestingController).expectOne(`${environment.apiBaseUrl}/auth/public-stats/`);
    const el: HTMLElement = fixture.nativeElement;
    const values = () => [...el.querySelectorAll('.stat__value')].map(v => v.textContent);
    return { fixture, request, el, values };
  }

  it('shows a skeleton, then the real numbers', () => {
    const { fixture, request, el, values } = open();
    expect(el.querySelectorAll('.stat__skeleton').length).toBe(3);
    expect(values()).toEqual([]);
    request.flush({ researchers: 75, papers: 1234, departments: 4, q1_journals: 9, papers_this_year: 147 });
    fixture.detectChanges();
    expect(values()).toEqual(['75', '1,234', '4']);
    expect(el.querySelector('.stat__skeleton')).toBeNull();
  });

  it('hides the numbers when the call fails', () => {
    const { fixture, request, el } = open();
    request.flush('down', { status: 503, statusText: 'Unavailable' });
    fixture.detectChanges();
    expect(el.querySelector('.stats')).toBeNull();
  });

  it('never shows a 0, also not for an answer that is not the statistics', () => {
    const { fixture, request, values } = open();
    request.flush({ researchers: 0, papers: 12, departments: '<html>' });
    fixture.detectChanges();
    expect(values()).toEqual(['12']);
  });

  it('links to the public dashboard', () => {
    const link = [...open().el.querySelectorAll('a')].find(a => a.textContent?.includes('View the college dashboard'));
    expect(link?.getAttribute('href')).toBe('/public/albaha-ccit/dashboard');
  });
});
