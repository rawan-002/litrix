import { TestBed } from '@angular/core/testing';
import { Component } from '@angular/core';
import { Title } from '@angular/platform-browser';
import { provideRouter, Router, Routes, TitleStrategy } from '@angular/router';
import { routes } from '../app.routes';
import { PageTitleStrategy } from './page-title.strategy';

@Component({ template: '' })
class Page {}

describe('Page titles', () => {
  it('writes "Users | Litrix", or only "Litrix" without a title', async () => {
    TestBed.configureTestingModule({
      providers: [
        provideRouter([{ path: 'users', title: 'Users', component: Page }, { path: 'welcome', component: Page }]),
        { provide: TitleStrategy, useExisting: PageTitleStrategy },
      ],
    });
    const router = TestBed.inject(Router), title = TestBed.inject(Title);
    await router.navigateByUrl('/users');
    expect(title.getTitle()).toBe('Users | Litrix');
    await router.navigateByUrl('/welcome');
    expect(title.getTitle()).toBe('Litrix');
  });

  it('every page except the welcome page has a title', () => {
    const pages = (list: Routes): Routes => list.flatMap(r => r.children ? pages(r.children) : r.loadComponent ? [r] : []);
    expect(pages(routes).filter(r => !r.title).map(r => r.path)).toEqual(['welcome']);
  });
});
