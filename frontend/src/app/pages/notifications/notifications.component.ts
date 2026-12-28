import { Component, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { Router } from '@angular/router';
import { NotificationsService, Notification } from '../../core/services/notifications.service';
import { IconComponent } from '../../shared/icon/icon.component';
import { PageHeaderComponent } from '../../shared/page-header/page-header.component';
import { LoadingComponent, EmptyComponent, LoadErrorComponent } from '../../shared/load-state/load-state.component';


@Component({
  selector: 'app-notifications',
  standalone: true,
  imports: [LoadErrorComponent, EmptyComponent, LoadingComponent, PageHeaderComponent, CommonModule, IconComponent],
  templateUrl: './notifications.component.html',
})
export class NotificationsComponent {
  protected svc = inject(NotificationsService);
  private router = inject(Router);

  readonly loading = signal(true);
  readonly loadFailed = signal(false);
  readonly filter = signal<'all' | 'unread'>('all');

  constructor() {
    this.load();
  }

  load() {
    this.loading.set(true);
    this.loadFailed.set(false);
    this.svc.load(this.filter() === 'unread').subscribe({
      next: () => this.loading.set(false),
      error: () => { this.loadFailed.set(true); this.loading.set(false); },
    });
  }

  setFilter(f: 'all' | 'unread') {
    this.filter.set(f);
    this.load();
  }

  markRead(id: number) {
    this.svc.markRead(id).subscribe();
  }

  markAllRead() {
    this.svc.markAllRead().subscribe();
  }

  delete(id: number) {
    this.svc.delete(id).subscribe();
  }

  // Open a notification: always mark it read; navigate only when
  // Metadata.target_url is a safe internal path -- the backend already
  // only ever writes a path that starts with "/" and not "//"
  // (accounts/notifications.py:create_notification), but this re-validates
  // independently rather than trusting that blindly, per the requirement
  // that the frontend itself gates navigation.
  open(n: Notification) {
    this.markRead(n.NotificationID);
    const url = n.Metadata?.target_url;
    if (this.isSafeTarget(url)) {
      this.router.navigateByUrl(url);
    }
  }

  isSafeTarget(url: unknown): url is string {
    return typeof url === 'string' && url.startsWith('/') && !url.startsWith('//');
  }

  formatDate(s: string): string {
    const d = new Date(s);
    const now = new Date();
    const diffMs = now.getTime() - d.getTime();
    const diffMin = Math.floor(diffMs / 60000);
    if (diffMin < 1) return 'just now';
    if (diffMin < 60) return `${diffMin}m ago`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}h ago`;
    const diffDay = Math.floor(diffHr / 24);
    if (diffDay < 7) return `${diffDay}d ago`;
    return d.toLocaleDateString('en-US', {
      year: 'numeric', month: 'short', day: 'numeric',
    });
  }

  // Full absolute timestamp for the relative date's tooltip.
  absoluteDate(s: string): string {
    return new Date(s).toLocaleString('en-US', {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit',
    });
  }

  iconFor(type: string): string {
    if (type.startsWith('registration') || type === 'invitation_accepted') return 'user-check';
    if (type.startsWith('campaign')) return 'clipboard-list';
    if (type.startsWith('affiliation_review')) return 'shield-check';
    if (type.startsWith('paper_submission')) return 'file-text';
    return 'bell';
  }
}
