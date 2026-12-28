// Landing page for unauthenticated visitors: quiet hero, one CTA, real numbers
// from the public-stats endpoint, and a feature grid. Behind guestGuard, so
// signed-in users get bounced to the dashboard.
import { Component, OnInit, computed, signal, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { HttpClient } from '@angular/common/http';
import { Router, RouterLink } from '@angular/router';
import { environment } from '../../../environments/environment';
import { COLLEGE_SLUG } from '../../core/college';

interface PublicStats {
  researchers:      number;
  papers:           number;
  departments:      number;
}

@Component({
  selector: 'app-welcome',
  standalone: true,
  imports: [CommonModule, RouterLink],
  templateUrl: './welcome.component.html',
  styleUrls: ['./welcome.component.scss'],
})
export class WelcomeComponent implements OnInit {
  private http   = inject(HttpClient);
  private router = inject(Router);

  readonly collegeSlug = COLLEGE_SLUG;
  readonly loading = signal<boolean>(true);
  readonly year    = new Date().getFullYear();

  private readonly data = signal<PublicStats | null>(null);

  /** Empty when the call failed, and never a 0: a missing number is left out. */
  readonly stats = computed(() => {
    const d = this.data();
    return [
      { label: 'Active Researchers', value: d?.researchers },
      { label: 'Confirmed Al-Baha Publications, all years', value: d?.papers },
      { label: 'Departments', value: d?.departments },
    ].filter((s): s is { label: string; value: number } => typeof s.value === 'number' && s.value > 0);
  });

  ngOnInit(): void {
    this.http.get<PublicStats>(`${environment.apiBaseUrl}/auth/public-stats/`).subscribe({
      next: d => { this.data.set(d); this.loading.set(false); },
      error: () => this.loading.set(false),
    });
  }

  // Smooth-scroll to an in-page section. preventDefault stops the router from
  // intercepting a bare href="#about" and forcing a reload.
  scrollTo(sectionId: string, event: Event): void {
    event.preventDefault();
    const target = document.getElementById(sectionId);
    if (target) {
      target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  goToLogin()    { this.router.navigate(['/login']); }
  goToRegister() { this.router.navigate(['/register']); }
}
