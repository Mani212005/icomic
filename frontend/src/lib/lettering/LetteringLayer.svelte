<script>
	import { onDestroy } from 'svelte';
	import { HEIGHT, pageWidth, bubblePath, shapePath } from './geometry.js';
	import { defaultFontStore, neededFonts } from './fonts.js';
	export let layout;
	export let idPrefix = layout.page_id;
	export let fontStore = defaultFontStore;
	let destroyed = false;
	let loadedVersion = 0;
	let activeStore = fontStore;
	const pendingLoads = new Set();
	const failedLoads = new Set();
	onDestroy(() => {
		destroyed = true;
	});
	function resolveFonts(store, ids, _version) {
		return Object.fromEntries(ids.map((id) => [id, store.get(id)]));
	}
	$: required = neededFonts(layout).filter((id) => fontStore.has(id));
	$: fonts = resolveFonts(fontStore, required, loadedVersion);
	$: ready = required.every((id) => Boolean(fonts[id]) || failedLoads.has(id));
	$: {
		const store = fontStore;
		if (store !== activeStore) {
			activeStore = store;
			pendingLoads.clear();
			failedLoads.clear();
		}
		for (const id of required) {
			if (!store.get(id) && !pendingLoads.has(id) && !failedLoads.has(id)) {
				pendingLoads.add(id);
				store.load(id).then(
					(font) => {
						if (!destroyed && store === fontStore && font) loadedVersion += 1;
					},
					() => {
						if (destroyed || store !== fontStore) return;
						failedLoads.add(id);
						loadedVersion += 1;
					}
				).finally(() => {
					if (store === activeStore) pendingLoads.delete(id);
				});
			}
		}
	}
	$: width = pageWidth(layout);
</script>

<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {HEIGHT}" class="lettering-layer" preserveAspectRatio="none" aria-hidden="true" visibility={ready ? undefined : 'hidden'}>
	{#each layout.bubbles as bubble, index (bubble.utterance_id)}
		{@const body = bubblePath(bubble, width)}
		<g data-utterance={bubble.utterance_id}>
			<defs>
				<clipPath id="{idPrefix}-{index}">
					<path d={body} />
					{#each bubble.thought_tail as shape}<path d={shapePath(shape, width)} />{/each}
				</clipPath>
			</defs>
			<g fill="white" stroke="black" stroke-width={(layout.stroke_width || 0.0013) * HEIGHT * 2} stroke-linejoin="round" clip-path="url(#{idPrefix}-{index})">
				<path d={body} />
				{#each bubble.thought_tail as shape}<path d={shapePath(shape, width)} />{/each}
			</g>
			<g fill="black">
				{#each bubble.lines as line}
					{@const font = fonts[line.font_id]}
					<g data-font={line.font_id} data-line={line.text}>
						{#if font}
							{#each line.glyphs as glyph}
								<path d={font.paths[glyph.glyph_id]} transform="translate({glyph.x * width} {glyph.y * HEIGHT}) scale({line.font_size * HEIGHT / font.units_per_em} {-line.font_size * HEIGHT / font.units_per_em})" />
							{/each}
						{/if}
					</g>
				{/each}
			</g>
		</g>
	{/each}
</svg>

<style>
	.lettering-layer { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; }
</style>
