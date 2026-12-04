import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { extname, resolve, sep } from 'node:path';
import { after, before, test } from 'node:test';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import { chromium } from 'playwright';
import { createServer as createViteServer } from 'vite';

const host = '127.0.0.1';
const mediaTypes = {
	'.css': 'text/css',
	'.html': 'text/html',
	'.js': 'text/javascript',
	'.json': 'application/json',
	'.png': 'image/png',
	'.svg': 'image/svg+xml',
	'.webp': 'image/webp',
	'.woff': 'font/woff',
	'.woff2': 'font/woff2'
};
let browser, demoServer, fixtureVite, fixtureHTTP, demoOrigin, fixtureOrigin;

async function listen(server) {
	await new Promise((ready, failed) => {
		server.once('error', failed);
		server.listen(0, host, ready);
	});
	return `http://${host}:${server.address().port}`;
}

before(async () => {
	const config = JSON.parse(await readFile('vercel.json', 'utf8'));
	assert.equal(config.buildCommand, 'npm run build:demo');
	const root = resolve(config.outputDirectory);
	assert.equal(config.outputDirectory, 'build');
	const rule = config.rewrites.find(({ source }) => source === '/(.*)');
	assert.equal(rule?.destination, '/200.html');
	const headers = config.headers.find(({ source }) => source === '/(.*)')?.headers;
	const csp = headers?.find(({ key }) => key === 'Content-Security-Policy')?.value;
	assert.ok(csp?.split(';').map((directive) => directive.trim()).includes("connect-src 'self'"));
	const fallback = await readFile(resolve(root, '200.html'));
	assert.match(fallback.toString(), /_app\/immutable\//);
	demoServer = createServer(async (request, response) => {
		const path = new URL(request.url, 'http://localhost').pathname;
		const file = resolve(root, '.' + (path === '/' ? '/index.html' : path));
		if (!file.startsWith(root + sep)) {
			response.writeHead(400).end();
			return;
		}
		try {
			const data = await readFile(file);
			response.writeHead(200, { 'Content-Type': mediaTypes[extname(file)] || 'application/octet-stream' }).end(data);
		} catch (error) {
			if (error.code === 'ENOENT' && !extname(path)) {
				response.writeHead(200, { 'Content-Type': 'text/html' }).end(fallback);
			} else {
				response.writeHead(404).end();
			}
		}
	});
	demoOrigin = await listen(demoServer);
	fixtureVite = await createViteServer({
		configFile: false,
		publicDir: 'static',
		plugins: [svelte()],
		server: { host, hmr: false, watch: null, middlewareMode: true }
	});
	fixtureHTTP = createServer(fixtureVite.middlewares);
	fixtureOrigin = await listen(fixtureHTTP);
	browser = await chromium.launch();
});

after(async () => {
	await browser?.close();
	await fixtureVite?.close();
	for (const server of [demoServer, fixtureHTTP]) {
		if (server) await new Promise((done) => server.close(done));
	}
});

async function usePage(t, origin, width, callback) {
	const context = await browser.newContext({
		viewport: { width, height: 900 },
		reducedMotion: 'reduce',
		serviceWorkers: 'block'
	});
	t.after(() => context.close());
	const problems = [];
	await context.route('**/*', (route) => {
		const url = new URL(route.request().url());
		if (url.origin === origin) return route.continue();
		problems.push(`unexpected browser request ${url}`);
		return route.abort();
	});
	const page = await context.newPage();
	page.setDefaultTimeout(6000);
	page.on('pageerror', (error) => problems.push(error.message));
	page.on('console', (message) => {
		if (message.type() === 'error') problems.push(message.text());
	});
	page.on('response', (response) => {
		if (response.status() >= 400) problems.push(`${response.status()} ${response.url()}`);
	});
	try {
		await callback(page);
	} catch (error) {
		if (problems.length) throw new Error(problems.join('\n'), { cause: error });
		throw error;
	}
	assert.deepEqual(problems, []);
}

const steps = ['Script', 'Characters', 'Outline', 'Panels', 'Drafts', 'Finish', 'Export'];

test('built icon derivatives retain their active colors and pixel bounds', async (t) => {
	await usePage(t, demoOrigin, 390, async (page) => {
		await page.goto(demoOrigin);
		for (const [file, size, bounds, corner, center] of [
			['favicon-32.png', 32, [1, 2, 32, 28], [0, 0, 0, 0], [75, 68, 65, 255]],
			['apple-touch-icon.png', 180, [0, 0, 180, 180], [255, 255, 255, 255], [75, 69, 66, 255]],
			['icon-192.png', 192, [0, 0, 192, 192], [255, 255, 255, 255], [75, 69, 66, 255]],
			['icon-512.png', 512, [0, 0, 512, 512], [255, 255, 255, 255], [75, 69, 66, 255]]
		]) {
			const actual = await page.evaluate(async (file) => {
				const image = await createImageBitmap(await (await fetch('/' + file)).blob());
				const { width, height } = image;
				const canvas = new OffscreenCanvas(width, height);
				const canvasContext = canvas.getContext('2d');
				canvasContext.drawImage(image, 0, 0);
				const { data } = canvasContext.getImageData(0, 0, width, height);
				let left = width, top = height, right = 0, bottom = 0;
				for (let y = 0; y < height; y++) {
					for (let x = 0; x < width; x++) {
						if (!data[(y * width + x) * 4 + 3]) continue;
						left = Math.min(left, x);
						top = Math.min(top, y);
						right = Math.max(right, x + 1);
						bottom = Math.max(bottom, y + 1);
					}
				}
				const pixel = (x, y) => Array.from(data.slice((y * width + x) * 4, (y * width + x) * 4 + 4));
				return [width, height, [left, top, right, bottom], pixel(0, 0), pixel(width / 2, height / 2)];
			}, file);
			assert.deepEqual(actual, [size, size, bounds, corner, center], file);
		}
	});
});

for (const width of [390, 1440]) {
	test(`built demo traverses all seven stages at ${width}px`, async (t) => {
		await usePage(t, demoOrigin, width, async (page) => {
			await page.goto(demoOrigin);
			await page.getByRole('heading', { name: 'Script', exact: true }).waitFor();
			await page.getByText('Meta AI sample. No charges.').waitFor();
			const menu = page.getByRole('button', { name: 'Menu', exact: true });
			const sidebar = page.locator('#app-sidebar');
			const nav = page.getByRole('navigation', { name: 'Stages' });
			await menu.focus();
			await page.keyboard.press('Enter');
			await nav.waitFor();
			await page.waitForFunction(() => document.activeElement?.matches('#app-sidebar button'));
			assert.equal(await sidebar.evaluate((element) => getComputedStyle(element).transitionDuration), '0s');
			if (width < 700) assert.equal(await sidebar.getAttribute('aria-modal'), 'true');
			await page.keyboard.press('Escape');
			await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Menu');
			assert.equal(await menu.getAttribute('aria-expanded'), 'false');

			for (const [index, stage] of steps.entries()) {
				if (await menu.getAttribute('aria-expanded') === 'false') await menu.click();
				await nav.getByRole('button', { name: new RegExp(`${index + 1}\\. ${stage}`) }).click();
				if (stage === 'Finish') await page.getByRole('combobox', { name: 'Finish' }).waitFor();
				else if (stage === 'Export') await page.getByRole('button', { name: 'Export PDF' }).waitFor();
				else await page.getByRole('heading', { name: stage, exact: true }).waitFor();
				assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true);
			}
		});
	});

	test(`overlay keyboard and pending generation stay responsive at ${width}px`, async (t) => {
		await usePage(t, fixtureOrigin, width, async (page) => {
			await page.goto(fixtureOrigin + '/test-fixtures/lettering.html');
			const bubble = page.getByRole('button', { name: 'Nia: We found it!' });
			await bubble.focus();
			await page.keyboard.press('Enter');
			const text = page.getByRole('textbox', { name: 'Text' });
			await text.waitFor();
			assert.equal(await text.evaluate((element) => element === document.activeElement), true);
			assert.equal(await text.evaluate((element) => getComputedStyle(element).transitionDuration), '0s');
			await page.keyboard.press('Escape');
			assert.equal(await bubble.evaluate((element) => element === document.activeElement), true);
			const frame = page.locator('.lettering-frame');
			const box = await frame.boundingBox();
			assert.ok(box && box.width > 100 && box.width <= width);
			assert.equal(await frame.locator('svg.lettering-layer').count(), 1);

			await page.evaluate(() => {
				const { api } = window.letteringFixture;
				const original = api.generateDraft.bind(api);
				api.generateDraft = async (...args) => {
					await new Promise((resume) => { window.releaseFixtureDraft = resume; });
					return original(...args);
				};
			});
			const card = page.locator('.page-preview-card').filter({ has: frame });
			const regenerate = card.getByRole('button', { name: /Regen/ });
			await regenerate.click();
			await page.waitForFunction(() => typeof window.releaseFixtureDraft === 'function');
			assert.equal(await regenerate.isDisabled(), true);
			await bubble.focus();
			await page.keyboard.press('Enter');
			await text.waitFor();
			await page.keyboard.press('Escape');
			await page.evaluate(() => window.releaseFixtureDraft());
			await regenerate.and(page.locator(':enabled')).waitFor();
		});
	});
}
