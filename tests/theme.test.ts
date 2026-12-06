import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  DEFAULT_THEME_PREFERENCE,
  THEME_OPTIONS,
  isDarkTheme,
  isValidThemePreference,
  resolveTheme,
  type ResolvedTheme,
} from '../src/lib/theme';
import { HeaderThemeSwitcher } from '../src/components/HeaderThemeSwitcher';

test('default theme preference is ink-ivory (墨玉双色)', () => {
  assert.equal(DEFAULT_THEME_PREFERENCE, 'ink-ivory');
  assert.equal(resolveTheme(DEFAULT_THEME_PREFERENCE, false), 'ink-ivory');
  assert.equal(resolveTheme(DEFAULT_THEME_PREFERENCE, true), 'ink-ivory');
});

test('resolveTheme maps explicit themes directly and system by prefersDark', () => {
  const explicit: ResolvedTheme[] = ['ink-ivory', 'alabaster', 'obsidian', 'midnight'];
  for (const theme of explicit) {
    assert.equal(resolveTheme(theme, false), theme);
    assert.equal(resolveTheme(theme, true), theme);
  }
  assert.equal(resolveTheme('system', false), 'ink-ivory');
  assert.equal(resolveTheme('system', true), 'obsidian');
});

test('isDarkTheme distinguishes light and dark themes accurately', () => {
  assert.equal(isDarkTheme('ink-ivory'), false);
  assert.equal(isDarkTheme('alabaster'), false);
  assert.equal(isDarkTheme('obsidian'), true);
  assert.equal(isDarkTheme('midnight'), true);
});

test('isValidThemePreference validates allowed values only', () => {
  assert.equal(isValidThemePreference('ink-ivory'), true);
  assert.equal(isValidThemePreference('alabaster'), true);
  assert.equal(isValidThemePreference('obsidian'), true);
  assert.equal(isValidThemePreference('midnight'), true);
  assert.equal(isValidThemePreference('system'), true);
  assert.equal(isValidThemePreference('unknown'), false);
  assert.equal(isValidThemePreference(''), false);
  assert.equal(isValidThemePreference(null), false);
  assert.equal(isValidThemePreference(123), false);
});

test('THEME_OPTIONS exposes all 4 curated themes with valid preview palettes', () => {
  assert.equal(THEME_OPTIONS.length, 4);
  const ids = new Set(THEME_OPTIONS.map((t) => t.id));
  assert.deepEqual([...ids], ['ink-ivory', 'alabaster', 'obsidian', 'midnight']);
  for (const opt of THEME_OPTIONS) {
    assert.match(opt.preview.sidebar, /^#[0-9A-Fa-f]{6}$/);
    assert.match(opt.preview.canvas, /^#[0-9A-Fa-f]{6}$/);
    assert.match(opt.preview.card, /^#[0-9A-Fa-f]{6}$/);
    assert.match(opt.preview.accent, /^#[0-9A-Fa-f]{6}$/);
  }
});

test('HeaderThemeSwitcher renders accessible trigger button with active theme label', () => {
  const html = renderToStaticMarkup(
    React.createElement(HeaderThemeSwitcher, {
      preference: 'obsidian',
      resolvedTheme: 'obsidian',
      onSelect: () => {},
    }),
  );
  assert.match(html, /aria-expanded="false"/);
  assert.match(html, /曜石暗夜/);
  assert.match(html, /#38BDF8/);
});
