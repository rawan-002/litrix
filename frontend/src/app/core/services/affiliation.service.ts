import { Injectable, computed, effect, inject, signal } from '@angular/core';
import { AuthService } from './auth.service';

// Platform-wide "Al-Baha output only" switch, for an Admin. For everybody else it
// is always on, also when an old "off" is stored; the server does the same. It
// drives every dashboard: when on, requests carry ?affiliation=albaha and the
// pages re-fetch.
// Persisted so the choice survives navigation and reload. Defaults to ON - the
// institution's own output is the primary view.
const STORAGE_KEY = 'litrix.albahaOnly';

@Injectable({ providedIn: 'root' })
export class AffiliationService {
  private readonly auth = inject(AuthService);
  private readonly choice = signal<boolean>(this.readInitial());

  /** The server also goes by the user type, see _albaha_only() in analytics/stats.py. */
  readonly canSwitch = computed(() => this.auth.user()?.user_type === 'Admin');
  readonly albahaOnly = computed(() => !this.canSwitch() || this.choice());

  constructor() {
    effect(() => {
      try {
        localStorage.setItem(STORAGE_KEY, this.choice() ? '1' : '0');
      } catch { /* storage unavailable (private mode) - ignore */ }
    });
  }

  toggle() {
    if (this.canSwitch()) this.choice.update(v => !v);
  }

  /** The query-param value, or null when the filter is off. */
  param(): 'albaha' | null {
    return this.albahaOnly() ? 'albaha' : null;
  }

  private readInitial(): boolean {
    try {
      const v = localStorage.getItem(STORAGE_KEY);
      if (v === '0') return false;
      if (v === '1') return true;
    } catch { /* ignore */ }
    return true;  // default ON
  }
}
