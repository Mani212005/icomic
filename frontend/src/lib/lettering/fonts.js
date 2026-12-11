// Vite dev serves JSON modules as JavaScript, which browsers reject when the import carries a
// `type: 'json'` attribute. Production bundles and plain Node require the attribute (or ignore it),
// so try the plain import first and fall back to the typed one.
const jsonModule = (plain, typed) => () => plain().catch(() => typed()).then((module) => module.default);

const FONT_LOADERS = {
	'comic-neue-v1': jsonModule(
		() => import('./fonts/comic-neue-v1.json'),
		() => import('./fonts/comic-neue-v1.json', { with: { type: 'json' } })
	),
	'noto-devanagari-v1': jsonModule(
		() => import('./fonts/noto-devanagari-v1.json'),
		() => import('./fonts/noto-devanagari-v1.json', { with: { type: 'json' } })
	)
};

export function createFontStore(loaders = FONT_LOADERS) {
	const loaded = new Map();
	const pending = new Map();
	return {
		has(fontId) {
			return Object.hasOwn(loaders, fontId);
		},
		get(fontId) {
			return loaded.get(fontId);
		},
		load(fontId) {
			if (loaded.has(fontId)) return Promise.resolve(loaded.get(fontId));
			if (pending.has(fontId)) return pending.get(fontId);
			const loader = Object.hasOwn(loaders, fontId) ? loaders[fontId] : null;
			if (!loader) return Promise.resolve(undefined);
			const request = new Promise((resolve) => resolve(loader())).then(
				(font) => {
					if (font) loaded.set(fontId, font);
					pending.delete(fontId);
					return font;
				},
				(error) => {
					pending.delete(fontId);
					throw error;
				}
			);
			pending.set(fontId, request);
			return request;
		}
	};
}

export const defaultFontStore = createFontStore();
export const neededFonts = (layout) => {
	const ids = new Set();
	for (const bubble of layout?.bubbles || []) {
		for (const line of bubble.lines || []) {
			if (line.font_id) ids.add(line.font_id);
		}
	}
	return [...ids];
};
