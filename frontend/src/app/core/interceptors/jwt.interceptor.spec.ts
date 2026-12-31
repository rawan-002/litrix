import { HttpClient, provideHttpClient, withInterceptors } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Router } from '@angular/router';
import { environment } from '../../../environments/environment';
import { PublicApiService } from '../../public/services/public-api.service';
import { AuthService } from '../services/auth.service';
import { jwtInterceptor } from './jwt.interceptor';

const API = environment.apiBaseUrl;
const LOGIN = { litrix_access: 'expired', litrix_refresh: 'old-refresh', litrix_user: '{"user_type":"Researcher"}' };

describe('jwtInterceptor with an expired login', () => {
  let http: HttpClient;
  let backend: HttpTestingController;
  const navigate = vi.fn();
  const unauthorized = { status: 401, statusText: 'Unauthorized' };
  const stored = () => Object.fromEntries(Object.keys(LOGIN).map(k => [k, localStorage.getItem(k)]));
  const clear = () => Object.keys(LOGIN).forEach(k => localStorage.removeItem(k));

  beforeEach(() => {
    Object.entries(LOGIN).forEach(([k, v]) => localStorage.setItem(k, v));
    navigate.mockClear();
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(withInterceptors([jwtInterceptor])), provideHttpClientTesting(),
        { provide: Router, useValue: { navigate } },
      ],
    });
    http = TestBed.inject(HttpClient);
    backend = TestBed.inject(HttpTestingController);
  });

  afterEach(() => { backend.verify(); clear(); });

  it('sends a public request without the token and leaves the login alone on a 401', () => {
    const api = TestBed.inject(PublicApiService);
    api.setTenantSlug('albaha');
    let status = 0;
    api.overview().subscribe({ error: e => (status = e.status) });
    const call = backend.expectOne(r => r.url.startsWith(`${API}/public/albaha/overview/`));
    expect(call.request.headers.has('Authorization')).toBe(false);
    call.flush(null, unauthorized);

    expect(status).toBe(401);
    backend.expectNone(`${API}/auth/refresh/`);
    expect(navigate).not.toHaveBeenCalled();
    expect(stored()).toEqual(LOGIN);
    expect(TestBed.inject(AuthService).isAuthenticated()).toBe(true);
  });

  it('refreshes the token of a normal request and sends it again', () => {
    let answer: unknown;
    http.get(`${API}/stats/overview/`).subscribe(r => (answer = r));
    const first = backend.expectOne(`${API}/stats/overview/`);
    expect(first.request.headers.get('Authorization')).toBe('Bearer expired');
    first.flush(null, unauthorized);
    backend.expectOne(`${API}/auth/refresh/`).flush({ access: 'fresh' });
    const second = backend.expectOne(`${API}/stats/overview/`);
    expect(second.request.headers.get('Authorization')).toBe('Bearer fresh');
    second.flush({ ok: true });
    expect(answer).toEqual({ ok: true });
    expect(navigate).not.toHaveBeenCalled();
  });

  it('signs out and goes to /welcome when a normal request cannot be refreshed', () => {
    http.get(`${API}/stats/overview/`).subscribe({ error: () => {} });
    backend.expectOne(`${API}/stats/overview/`).flush(null, unauthorized);
    backend.expectOne(`${API}/auth/refresh/`).flush(null, unauthorized);
    backend.match(`${API}/auth/logout/`);
    expect(navigate).toHaveBeenCalledWith(['/welcome']);
    expect(stored()).toEqual({ litrix_access: null, litrix_refresh: null, litrix_user: null });
  });
});
