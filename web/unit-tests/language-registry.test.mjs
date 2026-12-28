// The rule for a translation that would change nothing; the server has the same.
// Run: node --test unit-tests/language-registry.test.mjs (from web/).
import assert from 'node:assert/strict';
import test from 'node:test';
import { translatesNothing } from '../src/lib/language-registry.ts';

test('a translation into its own language is told apart from one into a region', () => {
  for (const [source, target] of [
    ['en', 'en'],
    ['en-GB', 'en-gb'],
    ['English', 'en'],
    ['pt-BR', 'pt']
  ])
    assert.equal(
      translatesNothing(source, target),
      true,
      `${source} ${target}`
    );
  for (const [source, target] of [
    ['pt', 'pt-BR'],
    ['en-GB', 'en-US'],
    ['de', 'en'],
    ['auto', 'en'],
    ['', 'en'],
    ['en', '']
  ])
    assert.equal(
      translatesNothing(source, target),
      false,
      `${source} ${target}`
    );
});
