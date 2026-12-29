import {
  Component, inject, signal, computed, OnInit, HostListener, DestroyRef,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterOutlet, RouterLink, RouterLinkActive, Router, NavigationEnd } from '@angular/router';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { filter } from 'rxjs';
import { AuthService } from '../../core/services/auth.service';
import { NotificationsService } from '../../core/services/notifications.service';
import { AffiliationService } from '../../core/services/affiliation.service';
import { IconComponent } from '../icon/icon.component';


interface NavItem {
  label: string;
  icon: string;
  route: string;
  permission?: string;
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
  private router = inject(Router);
  private destroyRef = inject(DestroyRef);

  readonly userMenuOpen = signal(false);

  // Mobile drawer state. The sidebar is a static column on lg+ screens and an
  // off-canvas drawer below that; this only drives the small-screen overlay.
  readonly sidebarOpen = signal(false);

  ngOnInit() {
    this.notifs.load(true).subscribe({ error: () => {} });
    this.followNavigation();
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

  private followNavigation() {
    this.router.events.pipe(
      filter((e): e is NavigationEnd => e instanceof NavigationEnd),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe(e => {
      this.currentUrl.set(e.urlAfterRedirects);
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

      // Always present; the page itself is an empty state when no campaigns are active.
      { label: 'My Reports', icon: 'file-text', route: '/my-reports' },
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
          { label: 'Affiliation Review', icon: 'shield-check', route: '/admin/affiliation-review' },
        // By user type, not by permission: the API allows Admin accounts only.
        this.auth.user()?.user_type === 'Admin' &&
          { label: 'Author Reconciliation', icon: 'user-check', route: '/admin/author-reconciliation' },
        // Same permission the backend's can_approve_merge() checks.
        manageUsers && { label: 'Duplicate Papers', icon: 'file-text', route: '/admin/duplicate-papers' },
        // Every reviewer (Dean/HoD) already holds this permission.
        can('approve_paper_submissions') &&
          { label: 'Paper Submissions', icon: 'file-text', route: '/admin/paper-submissions' },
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
