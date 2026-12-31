import { signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { AffiliationService } from './affiliation.service';
import { AuthService } from './auth.service';

const KEY = 'litrix.albahaOnly';

describe('AffiliationService', () => {
  const user = signal<{ user_type: string } | null>(null);

  function open(user_type: string | null, stored?: string) {
    localStorage.removeItem(KEY);
    if (stored) localStorage.setItem(KEY, stored);
    user.set(user_type ? { user_type } : null);
    TestBed.configureTestingModule({ providers: [{ provide: AuthService, useValue: { user } }] });
    return TestBed.inject(AffiliationService);
  }

  afterEach(() => localStorage.removeItem(KEY));

  it('is always on for everybody who is not an Admin, also with an old "off"', () => {
    for (const type of ['Researcher', 'HoD', 'Dean', null]) {
      const service = open(type, '0');
      expect([service.canSwitch(), service.albahaOnly()]).toEqual([false, true]);
      service.toggle();
      expect(service.albahaOnly()).toBe(true);
      TestBed.resetTestingModule();
    }
  });

  it('is the choice of an Admin, on by default', () => {
    const service = open('Admin');
    expect([service.canSwitch(), service.albahaOnly()]).toEqual([true, true]);
    service.toggle();
    TestBed.tick();
    expect([service.albahaOnly(), localStorage.getItem(KEY)]).toEqual([false, '0']);
    TestBed.resetTestingModule();
    expect(open('Admin', '0').albahaOnly()).toBe(false);
  });

  it('follows the person who signs in on the same browser', () => {
    const service = open('Admin', '0');
    expect(service.albahaOnly()).toBe(false);
    user.set({ user_type: 'Researcher' });
    expect(service.albahaOnly()).toBe(true);
  });
});
