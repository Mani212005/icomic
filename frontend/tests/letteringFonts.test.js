import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { createFontStore, defaultFontStore, neededFonts } from '../src/lib/lettering/fonts.js';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/lettering.json', import.meta.url), 'utf8'));

test('defaultFontStore stays empty until a font is explicitly loaded', () => {
	assert.equal(defaultFontStore.has('comic-neue-v1'), true);
	assert.equal(defaultFontStore.has('noto-devanagari-v1'), true);
	assert.equal(defaultFontStore.get('comic-neue-v1'), undefined);
	assert.equal(defaultFontStore.get('noto-devanagari-v1'), undefined);
});

test('createFontStore deduplicates concurrent loads, caches results, and retries after rejection', async () => {
	let resolveFirst;
	let comicCalls = 0;
	let devCalls = 0;
	const comicStub = { units_per_em: 1000, paths: { 1: 'M0 0' } };
	const devStub = { units_per_em: 1000, paths: { 2: 'M1 1' } };
	const store = createFontStore({
		'comic-neue-v1': () => {
			comicCalls += 1;
			return new Promise((resolve) => { resolveFirst = resolve; });
		},
		'noto-devanagari-v1': async () => {
			devCalls += 1;
			if (devCalls === 1) throw new Error('transient');
			return devStub;
		}
	});

	assert.equal(store.has('comic-neue-v1'), true);
	assert.equal(store.has('unknown-font'), false);
	assert.equal(store.get('comic-neue-v1'), undefined);
	assert.equal(await store.load('unknown-font'), undefined);

	const p1 = store.load('comic-neue-v1');
	const p2 = store.load('comic-neue-v1');
	assert.equal(p1, p2);
	assert.equal(comicCalls, 1);

	resolveFirst(comicStub);
	assert.deepEqual(await Promise.all([p1, p2]), [comicStub, comicStub]);
	assert.equal(store.get('comic-neue-v1'), comicStub);
	assert.equal(await store.load('comic-neue-v1'), comicStub);
	assert.equal(comicCalls, 1);

	await assert.rejects(store.load('noto-devanagari-v1'), /transient/);
	assert.equal(store.get('noto-devanagari-v1'), undefined);
	assert.equal(await store.load('noto-devanagari-v1'), devStub);
	assert.equal(devCalls, 2);
});

test('neededFonts and default lazy loaders resolve local glyph tables hermetically', async () => {
	assert.deepEqual(neededFonts(fixture.layout), ['comic-neue-v1']);
	assert.equal(neededFonts(fixture.layout).includes('comic-neue-v1'), true);
	assert.equal(neededFonts(fixture.layout).includes('noto-devanagari-v1'), false);
	assert.deepEqual(neededFonts({ bubbles: [] }), []);

	const [comic, devanagari] = await Promise.all([defaultFontStore.load('comic-neue-v1'), defaultFontStore.load('noto-devanagari-v1')]);
	assert.equal(typeof comic.units_per_em, 'number');
	assert.ok(Object.keys(comic.paths).length > 100);
	assert.equal(typeof devanagari.units_per_em, 'number');
	assert.ok(Object.keys(devanagari.paths).length > 100);
});
