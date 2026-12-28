import {
  Component, inject, signal, computed, OnInit, HostListener, DestroyRef,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterOutlet, RouterLink, RouterLinkActive, Router, NavigationEnd } from '@angular/router';
import { HttpClient } from '@angular/common/http';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { Observable, filter, map } from 'rxjs';
import { environment } from '../../../environments/environment';
import { AuthService } from '../../core/services/auth.service';
import { NotificationsService } from '../../core/services/notifications.service';
import { LitrixApiService } from '../../services/litrix-api.service';
import { AffiliationService } from '../../core/services/affiliation.service';
import { IconComponent } from '../icon/icon.component';


interface NavItem {
  label: string;
  icon: string;
  route: string;
  permission?: string;
  // Optional badge count (e.g. pending reports) - a signal getter so the
  // template re-reads it without rebuilding the whole nav.
  badge?: () => number;
}

// Sidebar sections: everyday items, then the admin tools in groups that open
// and close, then account links.
interface NavSection {
  heading: string | null;
  items: NavItem[];
  collapsible?: boolean;
}

const OPEN_GROUPS_KEY = 'litrix_nav_open';

function storedOpenGroups(): string[] {
  try {
    const stored = JSON.parse(localStorage.getItem(OPEN_GROUPS_KEY) || '[]');
    return Array.isArray(stored) ? stored : [];
  } catch {
    return [];
  }
}


@Component({
  selector: 'app-layout',
  standalone: true,
  imports: [CommonModule, RouterOutlet, RouterLink, RouterLinkActive, IconComponent],
  templateUrl: './layout.component.html',
})
export class LayoutComponent implements OnInit {
  protected auth = inject(AuthService);
  protected notifs = inject(NotificationsService);
  protected affiliation = inject(AffiliationService);
  private api = inject(LitrixApiService);
  private router = inject(Router);
  private http = inject(HttpClient);
  private destroyRef = inject(DestroyRef);

  readonly userMenuOpen = signal(false);

  // Mobile drawer state. The sidebar is a static column on lg+ screens and an
  // off-canvas drawer below that; this only drives the small-screen overlay.
  readonly sidebarOpen = signal(false);

  // Unfinished campaign submissions (pending / in_progress / reopened),
  // shown as the badge on "My Reports". Loaded once on init; the
  // my-reports page calls reloadPendingReports() after a submit.
  readonly pendingReports = signal(0);

  ngOnInit() {
    this.notifs.load(true).subscribe({ error: () => {} });
    this.reloadPendingReports();
    this.followNavigation();
    this.navSections().flatMap(s => s.items).filter(i => i.route in this.waitingSources)
      .forEach(i => this.loadWaiting(i.route));
    // Refresh the cached user so fields added after their last login (e.g.
    // photo_url) populate without forcing a re-login. Silent on failure -
    // the stored session stays valid.
    this.auth.fetchMe().subscribe({ error: () => {} });
  }

  // --- groups of the sidebar ---
  private readonly openGroups = signal<string[]>(storedOpenGroups());
  private readonly currentUrl = signal(this.router.url);

  private isAt(route: string, url: string): boolean {
    const path = url.split(/[?#]/)[0];
    return path === route || path.startsWith(route + '/');
  }

  /** The group of the open page. It cannot be closed. */
  hasOpenPage(section: NavSection): boolean {
    return section.items.some(i => this.isAt(i.route, this.currentUrl()));
  }

  isOpen(section: NavSection): boolean {
    return !section.collapsible || this.hasOpenPage(section) || this.openGroups().includes(section.heading!);
  }

  toggleGroup(section: NavSection) {
    if (this.hasOpenPage(section)) return;
    const name = section.heading!;
    this.openGroups.update(open => open.includes(name) ? open.filter(g => g !== name) : [...open, name]);
    try {
      localStorage.setItem(OPEN_GROUPS_KEY, JSON.stringify(this.openGroups()));
    } catch { /* storage is off: the choice lasts until the page is closed */ }
  }

  /** Waiting items of a closed group, so they are not hidden with it. */
  waitingIn(section: NavSection): number {
    return section.items.reduce((sum, i) => sum + (i.badge?.() ?? 0), 0);
  }

  // --- waiting items on the review links ---
  // The lists of the review pages, asked for one row where they send a total.
  private readonly waitingSources: Record<string, () => Observable<number>> = {
    '/admin/affiliation-review': () => this.http
      .get<{ total: number }>(`${environment.apiBaseUrl}/affiliation-review/papers/?limit=1`).pipe(map(r => r.total)),
    '/admin/author-reconciliation': () => this.http
      .get<{ pending: number }>(`${environment.apiBaseUrl}/admin/author-review-queue/stats/`).pipe(map(r => r.pending)),
    '/admin/paper-submissions': () => this.http
      .get<{ results: unknown[] }>(`${environment.apiBaseUrl}/paper-submissions/?role=reviewer&limit=100`)
      .pipe(map(r => r.results.length)),
  };
  private readonly waiting = signal<Record<string, number>>({});

  private reviewLink(label: string, icon: string, route: string): NavItem {
    return { label, icon, route, badge: () => this.waiting()[route] ?? 0 };
  }

  private loadWaiting(route: string) {
    this.waitingSources[route]().subscribe({
      next: n => this.waiting.update(w => ({ ...w, [route]: n || 0 })),
      error: () => {},   // a count is only a hint
    });
  }

  private followNavigation() {
    this.router.events.pipe(
      filter((e): e is NavigationEnd => e instanceof NavigationEnd),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe(e => {
      // Leaving a review page: something was probably decided there.
      const left = Object.keys(this.waitingSources).find(r => this.isAt(r, this.currentUrl()));
      this.currentUrl.set(e.urlAfterRedirects);
      if (left && !this.isAt(left, e.urlAfterRedirects)) this.loadWaiting(left);
    });
  }

  reloadPendingReports() {
    this.api.getMyReports().subscribe({
      next: r => this.pendingReports.set(r.pending_count ?? 0),
      error: () => this.pendingReports.set(0),
    });
  }

  // Cmd/Ctrl+K jumps to search - the familiar Spotlight/Slack shortcut.
  @HostListener('document:keydown', ['$event'])
  handleKeydown(ev: KeyboardEvent) {
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'k') {
      ev.preventDefault();
      this.router.navigate(['/search']);
    }
  }

  readonly navSections = computed<NavSection[]>(() => {
    const main: NavItem[] = [
      { label: 'Dashboard',     icon: 'home',   route: '/' },
      { label: 'Search',        icon: 'search', route: '/search' },

      // Always present; the badge surfaces pending work, and the page
      // itself is an empty state when no campaigns are active.
      {
        label: 'My Reports',
        icon:  'file-text',
        route: '/my-reports',
        badge: () => this.pendingReports(),
      },
    ];

    // Shown to anyone with a "view researchers" perm (Admin/Dean/HoD);
    // the page scopes the data by role itself.
    if (this.auth.hasPermission('view_all_researchers') ||
        this.auth.hasPermission('view_dept_researchers') ||
        this.auth.hasPermission('manage_departments')) {
      main.push({ label: 'Departments', icon: 'building', route: '/departments' });
    }

    // Open to everyone; route stays /network even though the label is
    // now "Collaboration" (renaming the route wasn't worth the churn).
    main.push({ label: 'Collaboration', icon: 'share', route: '/network' });

    // Up top so it reads as a first-class feature (RAG wiring lands later).
    main.push({ label: 'Litrix AI', icon: 'sparkles', route: '/ai' });

    // Admin-only tools. Each link keeps its own permission check; a group
    // without a visible link is not shown.
    const can = (permission: string) => this.auth.hasPermission(permission);
    const manageUsers = can('manage_users');
    const groups: { heading: string; items: (NavItem | false)[] }[] = [
      { heading: 'Review', items: [
        // Deliberately separate from manage_users: a different review queue.
        can('review_affiliation') &&
          this.reviewLink('Affiliation Review', 'shield-check', '/admin/affiliation-review'),
        // By user type, not by permission: the API allows Admin accounts only.
        this.auth.user()?.user_type === 'Admin' &&
          this.reviewLink('Author Reconciliation', 'user-check', '/admin/author-reconciliation'),
        // Same permission the backend's can_approve_merge() checks. No count: the
        // server would have to compare every pair of papers for it.
        manageUsers && { label: 'Duplicate Papers', icon: 'file-text', route: '/admin/duplicate-papers' },
        // Every reviewer (Dean/HoD) already holds this permission.
        can('approve_paper_submissions') &&
          this.reviewLink('Paper Submissions', 'file-text', '/admin/paper-submissions'),
      ] },
      { heading: 'Data', items: [
        can('trigger_sync') && { label: 'Add Paper', icon: 'file-text', route: '/admin/papers/new' },
        can('trigger_sync') && { label: 'Web of Science import', icon: 'upload', route: '/admin/wos-import' },
        can('trigger_sync') && { label: 'Sync Control', icon: 'refresh', route: '/admin/sync' },
      ] },
      { heading: 'Reports', items: [
        (can('view_all_researchers') || can('view_dept_researchers')) &&
          { label: 'Accreditation KPIs', icon: 'award', route: '/admin/kpis' },
        // For campaign managers and HoD-style read access.
        (can('manage_campaigns') || can('view_campaign_reports')) &&
          { label: 'Research Reports', icon: 'clipboard-list', route: '/admin/research-reports' },
      ] },
      { heading: 'People', items: [
        can('approve_registrations') && { label: 'Registrations', icon: 'user-check', route: '/admin/registrations' },
        manageUsers && { label: 'Users', icon: 'users', route: '/admin/users' },
        manageUsers && { label: 'Invitations', icon: 'mail', route: '/admin/invitations' },
        can('manage_roles') && { label: 'Roles & Permissions', icon: 'shield-check', route: '/admin/roles' },
      ] },
      { heading: 'System', items: [
        can('view_audit_log') && { label: 'Audit Log', icon: 'scroll', route: '/admin/audit' },
      ] },
    ];
    const admin: NavSection[] = groups
      .map(g => ({ heading: g.heading, collapsible: true, items: g.items.filter((i): i is NavItem => !!i) }))
      .filter(g => g.items.length > 0);

    // Account links live here too (not just in the avatar menu at the
    // bottom) so they're reachable in one place without hunting.
    const account: NavItem[] = [
      { label: 'My Profile',    icon: 'user', route: '/me' },
      { label: 'Notifications', icon: 'bell', route: '/notifications' },
    ];

    return [{ heading: null, items: main }, ...admin, { heading: 'Account', items: account }];
  });

  readonly initials = computed(() => {
    const name = this.auth.user()?.full_name || this.auth.user()?.email || '';
    return name.split(' ').slice(0, 2).map(s => s[0] || '').join('').toUpperCase() || '?';
  });

  toggleSidebar() {
    this.sidebarOpen.update(v => !v);
  }

  closeSidebar() {
    this.sidebarOpen.set(false);
  }

  toggleUserMenu() {
    this.userMenuOpen.update(v => !v);
  }

  closeUserMenu() {
    this.userMenuOpen.set(false);
  }

  logout() {
    this.userMenuOpen.set(false);
    this.auth.logout();
  }
}
