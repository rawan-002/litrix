import {
  Component, DestroyRef, ElementRef, HostListener, afterNextRender, Injector,
  inject, signal, computed, effect, untracked, viewChild,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { HttpClient } from '@angular/common/http';
import { environment } from '../../../../environments/environment';
import { isLatinName, joinEnglishName } from '../../../shared/utils/researcher-name';
import { realEmail } from '../../../shared/utils/placeholder-email';
import { RANK_OPTIONS, rankLabel } from '../../../shared/utils/rank-label';
import { DialogService } from '../../../shared/feedback/dialog.service';
import { ToastService } from '../../../shared/feedback/toast.service';
import { PageHeaderComponent } from '../../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../../shared/load-state/load-state.component';


interface User {
  UserID: number;
  // Nullable in practice - 3 live rows have no Email (verified live) - the
  // old `string` type here is what let the search crash past TypeScript.
  Email: string | null;
  FullName_Ar: string | null;
  ScholarDisplayName: string | null;
  FirstName: string | null;
  MiddleName: string | null;
  LastName: string | null;
  UserType: string;
  AccountStatus: string;
  IsActive: boolean;
  EmailVerified: boolean;
  Scholar_ID: string | null;
  Orcid_ID: string | null;
  Scopus_ID: string | null;
  WosResearcherID: string | null;
  LastLoginAt: string | null;
  CreatedAt: string;
  RoleID: number | null;
  role_name: string | null;
  // From the LATERAL Works_In join - lets admins see a user's department at a
  // glance, which matters when promoting a Researcher to HoD of it. It falls
  // back to a past department, so check IsCurrentPosition before calling it
  // the current one.
  DepartmentID: number | null;
  DepartmentName: string | null;
  IsCurrentPosition: boolean | null;
  AcademicRank: string | null;
}

interface Department {
  department_id: number;
  department_name: string;
}

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

// Editable fields, mirroring the backend whitelist in update_user. UserID,
// Litrix_ID, PasswordHash, and Scholar_ID are deliberately not here - they go
// through different paths.
interface EditForm {
  email:          string;
  full_name_ar:   string;
  first_name:     string;
  middle_name:    string;
  last_name:      string;
  user_type:      string;
  account_status: string;
  is_active:      boolean;
  role_id:        number | null;
  wos_researcher_id: string;
}

type MenuAction = 'transfer' | 'rank' | 'role' | 'active' | 'delete';

// Offsets from the viewport edges; either top or bottom is set, depending on
// which side of the ⋯ button has more room.
interface MenuPosition {
  top: number | null;
  bottom: number | null;
  right: number;
  maxHeight: number;
}

const MENU_WIDTH = 224;   // w-56
const MENU_HEIGHT = 230;  // all items at 40px - enough to open downwards
const MENU_GAP = 4;       // between the button and the menu
const VIEWPORT_MARGIN = 8;

interface Role {
  RoleID: number;
  Name: string;
  Description: string;
  IsSystem: boolean;
}


@Component({
  selector: 'app-users',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule, FormsModule],
  templateUrl: './users.component.html',
})
export class UsersComponent {
  private dialog = inject(DialogService);
  private toast = inject(ToastService);
  private http = inject(HttpClient);
  private API = `${environment.apiBaseUrl}/auth`;

  readonly users = signal<User[]>([]);
  readonly roles = signal<Role[]>([]);
  readonly departments = signal<Department[]>([]);
  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  readonly search = signal('');
  readonly editingId = signal<number | null>(null);
  readonly rankOptions = RANK_OPTIONS;
  readonly rankLabel = rankLabel;

  displayName(u: User): string {
    const english = [u.ScholarDisplayName, joinEnglishName(u.FirstName, u.LastName)].find(isLatinName);
    return english || u.FullName_Ar?.trim() || `User #${u.UserID}`;
  }

  /** "" when the stored address is only a placeholder of the import. */
  email(u: User): string {
    return realEmail(u.Email);
  }

  roleName(id: number | null): string {
    return id === null ? 'No role' : this.roles().find(r => r.RoleID === id)?.Name ?? `Role #${id}`;
  }

  // Row currently being deleted - drives its spinner / disabled state.
  readonly deletingId = signal<number | null>(null);

  // Delete-confirm target; null means the modal is closed.
  readonly pendingDelete = signal<User | null>(null);

  // Edit-modal state; null means closed.
  readonly editingUser = signal<User | null>(null);
  readonly editForm   = signal<EditForm | null>(null);
  readonly savingEdit = signal(false);
  // Saving a new role takes a second click that names the old and the new one.
  readonly confirmingEditRole = signal(false);

  // Role-change modal state; null means closed.
  readonly roleUser = signal<User | null>(null);
  readonly newRoleId = signal<number | null>(null);

  // Transfer-department modal state; null means closed.
  readonly transferringUser = signal<User | null>(null);
  readonly transferForm = signal<{ department_id: number | null; effective_date: string } | null>(null);
  readonly savingTransfer = signal(false);

  // Rank-change modal state; null means closed.
  readonly rankEditingUser = signal<User | null>(null);
  readonly rankForm = signal<{ rank: string; effective_date: string } | null>(null);
  readonly savingRank = signal(false);

  // The search matches everything a name could be typed as. Every field can be
  // null, so each one is guarded.
  private readonly matching = computed(() => {
    const q = this.search().trim().toLowerCase();
    const department = this.departmentFilter(), role = this.roleFilter();
    return this.users().filter(u =>
      (department === 'all' || u.DepartmentID === department) &&
      (role === 'all' || u.RoleID === role) &&
      (!q ||
      this.email(u).toLowerCase().includes(q) ||
      (u.FullName_Ar || '').toLowerCase().includes(q) ||
      (u.ScholarDisplayName || '').toLowerCase().includes(q) ||
      (u.FirstName || '').toLowerCase().includes(q) ||
      (u.LastName || '').toLowerCase().includes(q) ||
      this.displayName(u).toLowerCase().includes(q))
    );
  });

  readonly filtered = computed(() => {
    const status = this.statusFilter();
    const matches = this.matching().filter(u => status === 'all' || this.hasStatus(u, status));
    if (this.sort() === 'newest') return matches;   // the order of the server
    const direction = this.sort() === 'name' ? 1 : -1;
    return matches
      .map(u => ({ u, name: this.displayName(u) }))
      .sort((a, b) => direction * a.name.localeCompare(b.name, 'en', { sensitivity: 'base' }))
      .map(x => x.u);
  });

  // null means "without a department" or "without a role".
  readonly departmentFilter = signal<number | null | 'all'>('all');
  readonly roleFilter = signal<number | null | 'all'>('all');
  readonly statusFilter = signal<'all' | 'active' | 'inactive' | 'unverified' | 'no-email'>('active');
  /** Inactive users who match everything else, while only active ones are shown. */
  readonly hiddenInactive = computed(() =>
    this.statusFilter() === 'active' ? this.matching().length - this.filtered().length : 0);
  readonly sort = signal<'name' | 'name-desc' | 'newest'>('name');
  readonly hasFilter = computed(() => !!this.search().trim() || this.departmentFilter() !== 'all'
    || this.roleFilter() !== 'all' || this.statusFilter() !== 'active');

  clearFilters() {
    this.search.set('');
    this.departmentFilter.set('all');
    this.roleFilter.set('all');
    this.statusFilter.set('active');
  }

  private hasStatus(u: User, status: 'active' | 'inactive' | 'unverified' | 'no-email'): boolean {
    switch (status) {
      case 'active':     return u.IsActive;
      case 'inactive':   return !u.IsActive;
      case 'unverified': return this.isUnverified(u);
      case 'no-email':   return !this.email(u);
    }
  }

  /** Only a real address can be verified by its owner. */
  isUnverified(u: User): boolean {
    return !u.EmailVerified && !!this.email(u);
  }

  // Lazy-render in batches instead of dumping every row into the DOM at
  // once, same pattern as the admin dashboard's classified-papers modal.
  readonly USERS_BATCH = 30;
  readonly usersShown = signal(this.USERS_BATCH);

  readonly visibleUsers = computed(() =>
    this.filtered().slice(0, this.usersShown())
  );

  showMoreUsers() {
    this.usersShown.update(n => n + this.USERS_BATCH);
  }

  // Reset to one batch whenever the search (or the underlying list) changes,
  // so "load more" always starts from the top of the new result set.
  private readonly usersBatchResetEffect = effect(() => {
    this.filtered();
    untracked(() => this.usersShown.set(this.USERS_BATCH));
  });

  // Per-row "a mutation is in flight" marker - drives the busy/disabled
  // state for role-change and activate/deactivate the same way deletingId
  // already does for delete.
  readonly busyId = signal<number | null>(null);

  // Row actions are locked while that row is being saved or deleted.
  isRowBusy(u: User): boolean {
    return this.deletingId() === u.UserID || this.busyId() === u.UserID;
  }

  // The ⋯ menu. One menu for the whole page, so only one can be open. Holds
  // the id, not the row, so a reload while open never shows stale data.
  private readonly injector = inject(Injector);
  private readonly menuEl = viewChild<ElementRef<HTMLElement>>('menu');
  private readonly menuUserId = signal<number | null>(null);
  private menuTrigger: HTMLElement | null = null;
  private menuTriggerTop = 0;
  readonly menuPosition = signal<MenuPosition | null>(null);
  readonly menuUser = computed(() => {
    const id = this.menuUserId();
    return id === null ? null : this.users().find(u => u.UserID === id) ?? null;
  });

  toggleMenu(u: User, ev: Event) {
    if (this.menuUserId() === u.UserID) {
      this.closeMenu();
      return;
    }
    const trigger = ev.currentTarget as HTMLElement;
    this.menuTrigger = trigger;
    const rect = trigger.getBoundingClientRect();
    this.menuTriggerTop = rect.top;
    this.menuPosition.set(this.placeMenu(rect));
    this.menuUserId.set(u.UserID);
    // Capture phase: scroll doesn't bubble, and the scroller may be any
    // ancestor. Only listened to while the menu is open.
    document.addEventListener('scroll', this.onScroll, { capture: true, passive: true });
    afterNextRender(() => this.menuItems()[0]?.focus({ preventScroll: true }), { injector: this.injector });
  }

  closeMenu(restoreFocus = false) {
    if (this.menuUserId() === null) return;
    document.removeEventListener('scroll', this.onScroll, { capture: true });
    this.menuUserId.set(null);
    this.menuPosition.set(null);
    if (restoreFocus) this.menuTrigger?.focus({ preventScroll: true });
    this.menuTrigger = null;
  }

  chooseMenuItem(u: User, action: MenuAction) {
    this.closeMenu(true);
    switch (action) {
      case 'transfer': return this.askTransfer(u);
      case 'rank':     return this.askRankChange(u);
      case 'role':     return this.askRoleChange(u);
      case 'active':   return this.toggleActive(u);
      case 'delete':   return this.askDelete(u);
    }
  }

  private placeMenu(button: DOMRect): MenuPosition {
    const width = document.documentElement.clientWidth;
    const height = window.innerHeight;
    const below = height - button.bottom - MENU_GAP - VIEWPORT_MARGIN;
    const above = button.top - MENU_GAP - VIEWPORT_MARGIN;
    const openDown = below >= MENU_HEIGHT || below >= above;
    return {
      top: openDown ? button.bottom + MENU_GAP : null,
      bottom: openDown ? null : height - button.top + MENU_GAP,
      // Right-aligned with the button, but never past either screen edge.
      right: Math.max(VIEWPORT_MARGIN, Math.min(width - button.right, width - MENU_WIDTH - VIEWPORT_MARGIN)),
      maxHeight: openDown ? below : above,
    };
  }

  private menuItems(): HTMLElement[] {
    return Array.from(this.menuEl()?.nativeElement.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
  }

  onMenuKeydown(ev: KeyboardEvent) {
    if (ev.key === 'Tab') {
      // Focus goes back to the button first, so Tab continues from there.
      this.closeMenu(true);
      return;
    }
    const items = this.menuItems();
    const at = items.indexOf(document.activeElement as HTMLElement);
    const next: Record<string, number> = {
      ArrowDown: (at + 1) % items.length,
      ArrowUp: (at - 1 + items.length) % items.length,
      Home: 0,
      End: items.length - 1,
    };
    if (!(ev.key in next)) return;
    ev.preventDefault();
    items[next[ev.key]].focus();
  }

  // Only when the button has moved: the event for a scroll that ended just
  // before the tap can arrive after the menu is already open.
  private readonly onScroll = (ev: Event) => {
    if (this.isInMenu(ev.target)) return;
    const top = this.menuTrigger?.getBoundingClientRect().top ?? 0;
    if (Math.abs(top - this.menuTriggerTop) > 1) this.closeMenu();
  };

  private isInMenu(target: EventTarget | null): boolean {
    return target instanceof Node && !!this.menuEl()?.nativeElement.contains(target);
  }

  // pointerdown, not click: iOS doesn't fire a document click for taps on
  // plain elements. The open menu's own button is left to toggleMenu().
  @HostListener('document:pointerdown', ['$event.target'])
  onPointerDown(target: EventTarget | null) {
    if (this.isInMenu(target)) return;
    if (target instanceof Node && this.menuTrigger?.contains(target)) return;
    this.closeMenu();
  }

  @HostListener('document:keydown.escape')
  onEscape() { this.closeMenu(true); }

  @HostListener('window:resize')
  onResize() { this.closeMenu(); }

  constructor() {
    inject(DestroyRef).onDestroy(() => this.closeMenu());
    this.load();
    this.http.get<{ roles: Role[] }>(`${this.API}/roles/`)
      .subscribe({
        next: r => this.roles.set(r.roles || []),
        error: () => this.roles.set([]),
      });
    this.http.get<{ departments: Department[] }>(`${this.API}/departments/`)
      .subscribe({
        next: r => this.departments.set(r.departments || []),
        error: () => this.departments.set([]),
      });
  }

  load() {
    this.loading.set(true);
    this.loadFailed.set(false);
    this.http.get<{ users: User[] }>(`${this.API}/users/`).subscribe({
      next: res => {
        // No value is active, as everywhere else on the site.
        this.users.set((res.users || []).map(u => ({ ...u, IsActive: u.IsActive !== false })));
        this.loading.set(false);
      },
      error: () => { this.loadFailed.set(true); this.loading.set(false); },
    });
  }

  async toggleActive(user: User) {
    const verb = user.IsActive ? 'Deactivate' : 'Activate';
    if (!(await this.dialog.confirm({
      title: `${verb} ${this.displayName(user)}?`,
      text: user.IsActive
        ? 'They will not be able to log in, will not be shown on the site and will not be counted as a researcher. Their papers stay.'
        : 'They will be able to log in, will be shown on the site and will be counted as a researcher again.',
      action: verb, destructive: user.IsActive,
    }))) return;
    this.update(user.UserID, { is_active: !user.IsActive });
  }

  askRoleChange(user: User) {
    this.newRoleId.set(user.RoleID);
    this.roleUser.set(user);
  }

  confirmRoleChange() {
    const user = this.roleUser(), roleId = this.newRoleId();
    if (!user || roleId === user.RoleID) return;
    this.roleUser.set(null);
    this.update(user.UserID, { role_id: roleId });
  }

  private update(userId: number, payload: any) {
    this.busyId.set(userId);
    this.http.patch(`${this.API}/users/${userId}/`, payload).subscribe({
      next: () => { this.busyId.set(null); this.load(); },
      // Re-sync on failure so the row doesn't keep an optimistic, wrong value.
      error: (err) => {
        this.busyId.set(null);
        this.toast.error(err?.error?.error || 'Failed to update user');
        this.load();
      },
    });
  }

  formatDate(s: string | null): string {
    if (!s) return '-';
    return new Date(s).toLocaleDateString('en-US', {
      year: 'numeric', month: 'short', day: 'numeric',
    });
  }

  // Delete is two-step: open the confirm modal, then commit.
  askDelete(user: User) { this.pendingDelete.set(user); }
  cancelDelete()        { this.pendingDelete.set(null); }

  confirmDelete() {
    const u = this.pendingDelete();
    if (!u) return;
    this.deletingId.set(u.UserID);
    this.http.delete<{ message: string; deleted?: any; unregistered?: any }>(
      `${this.API}/users/${u.UserID}/`,
    ).subscribe({
      next: (res) => {
        // Drop the row locally so it feels instant.
        this.users.update(list => list.filter(x => x.UserID !== u.UserID));
        this.deletingId.set(null);
        this.pendingDelete.set(null);
        // Tell the admin when the user was un-registered (papers kept) vs deleted.
        if (res?.unregistered) {
          this.toast.info(res.message);
        }
      },
      error: err => {
        this.deletingId.set(null);
        this.toast.error(err?.error?.error || 'Failed to delete user');
      },
    });
  }

  currentDepartmentId(u: User): number | null {
    return u.IsCurrentPosition ? u.DepartmentID : null;
  }

  // Transfer department: open modal preselected on the current department
  // (Transfer stays disabled until another one is picked), default
  // effective_date to today, submit via POST.
  askTransfer(user: User) {
    this.transferringUser.set(user);
    this.transferForm.set({
      department_id: this.currentDepartmentId(user),
      effective_date: todayIso(),
    });
  }

  cancelTransfer() {
    this.transferringUser.set(null);
    this.transferForm.set(null);
  }

  confirmTransfer() {
    const u = this.transferringUser();
    const f = this.transferForm();
    if (!u || !f || !f.department_id || f.department_id === this.currentDepartmentId(u)) return;

    this.savingTransfer.set(true);
    this.http.post(`${this.API}/users/${u.UserID}/transfer/`, {
      department_id: f.department_id,
      effective_date: f.effective_date,
    }).subscribe({
      next: () => {
        this.savingTransfer.set(false);
        this.cancelTransfer();
        this.load();
      },
      error: err => {
        this.savingTransfer.set(false);
        this.toast.error(err?.error?.error || 'Failed to transfer department');
      },
    });
  }

  // Rank change: open modal on a clone, default effective_date to today and
  // the rank select to the user's current rank (or the first option).
  askRankChange(user: User) {
    const current = rankLabel(user.AcademicRank);
    this.rankEditingUser.set(user);
    this.rankForm.set({
      rank: this.rankOptions.includes(current) ? current : this.rankOptions[0],
      effective_date: todayIso(),
    });
  }

  cancelRankChange() {
    this.rankEditingUser.set(null);
    this.rankForm.set(null);
  }

  confirmRankChange() {
    const u = this.rankEditingUser();
    const f = this.rankForm();
    if (!u || !f) return;

    this.savingRank.set(true);
    this.http.patch(`${this.API}/users/${u.UserID}/rank/`, {
      rank: f.rank,
      effective_date: f.effective_date,
    }).subscribe({
      next: () => {
        this.savingRank.set(false);
        this.cancelRankChange();
        this.load();
      },
      error: err => {
        this.savingRank.set(false);
        this.toast.error(err?.error?.error || 'Failed to update rank');
      },
    });
  }

  // Edit opens the modal on a clone and saves via PATCH; the row only reloads
  // on success, so a failed save never leaves the table showing wrong data.
  askEdit(user: User) {
    this.confirmingEditRole.set(false);
    this.editingUser.set(user);
    this.editForm.set({
      email:          this.email(user),
      full_name_ar:   user.FullName_Ar || '',
      first_name:     user.FirstName || '',
      middle_name:    user.MiddleName || '',
      last_name:      user.LastName || '',
      user_type:      user.UserType || 'Researcher',
      account_status: user.AccountStatus || 'Active',
      is_active:      !!user.IsActive,
      role_id:        user.RoleID,
      wos_researcher_id: user.WosResearcherID || '',
    });
  }

  cancelEdit() {
    this.editingUser.set(null);
    this.editForm.set(null);
  }

  saveEdit() {
    const u = this.editingUser();
    const f = this.editForm();
    if (!u || !f) return;

    // Send only changed fields so the audit log stays clean.
    const payload: any = {};
    if (f.email          !== this.email(u))  payload.email          = f.email.trim();
    if (f.full_name_ar   !== (u.FullName_Ar    || ''))  payload.full_name_ar   = f.full_name_ar.trim();
    if (f.first_name     !== (u.FirstName      || ''))  payload.first_name     = f.first_name.trim();
    if (f.middle_name    !== (u.MiddleName     || ''))  payload.middle_name    = f.middle_name.trim();
    if (f.last_name      !== (u.LastName       || ''))  payload.last_name      = f.last_name.trim();
    if (f.user_type      !== u.UserType)                payload.user_type      = f.user_type;
    if (f.account_status !== u.AccountStatus)           payload.account_status = f.account_status;
    if (f.is_active      !== u.IsActive)                payload.is_active      = f.is_active;
    if (f.role_id        !== u.RoleID)                  payload.role_id        = f.role_id;
    const researcherId = f.wos_researcher_id.trim();
    if (researcherId     !== (u.WosResearcherID || '')) payload.wos_researcher_id = researcherId;

    if (Object.keys(payload).length === 0) {
      this.cancelEdit();
      return;
    }
    if ('role_id' in payload && !this.confirmingEditRole()) {
      this.confirmingEditRole.set(true);
      return;
    }

    this.savingEdit.set(true);
    this.http.patch(`${this.API}/users/${u.UserID}/`, payload).subscribe({
      next: () => {
        this.savingEdit.set(false);
        this.cancelEdit();
        this.load();
      },
      error: err => {
        this.savingEdit.set(false);
        this.toast.error(err?.error?.error || 'Failed to save changes');
      },
    });
  }

  // Set one field on the form signal - keeps the template's (ngModelChange)
  // one-liners tidy.
  patchForm<K extends keyof EditForm>(key: K, value: EditForm[K]) {
    const f = this.editForm();
    if (!f) return;
    this.confirmingEditRole.set(false);
    this.editForm.set({ ...f, [key]: value });
  }
}
