<script lang="ts">
	import '../app.css';
	import { page } from '$app/stores';
	import { goto } from '$app/navigation';
	import { onMount } from 'svelte';
	import Header from '$lib/Header.svelte';
	import Sidebar from '$lib/Sidebar.svelte';
	import ChatDrawer from '$lib/ChatDrawer.svelte';
	import { installAuthInterceptor } from '$lib/apiClient';
	import { restoreSession, isReady, isAuthenticated } from '$lib/auth.svelte';

	// Called at module scope, not in onMount: a child page's onMount runs before
	// the layout's, so a request could otherwise be sent before the interceptor
	// exists. Idempotent, so the server and client graphs register one pair.
	installAuthInterceptor();

	let { children } = $props();
	let chatDrawerOpen = $state(false);

	onMount(async () => {
		// Resolves either a stored session or one left by the OAuth redirect.
		await restoreSession();
	});

	const isLoginRoute = $derived($page.url.pathname === '/login');

	// Send unauthenticated visitors to the login route, and keep them there.
	$effect(() => {
		if (isReady() && !isAuthenticated() && !isLoginRoute) {
			goto('/login');
		}
	});

	// The chrome needs a session: it renders navigation and opens the agent
	// socket, both of which require a token.
	const showChrome = $derived(isReady() && isAuthenticated() && !isLoginRoute);

	// Until the session resolves, render nothing on a protected route. The
	// previous version rendered the page from its else branch, so every page
	// mounted immediately on a fresh load and fired its fetches before any token
	// existed - which is why they all came back 401 with no auth header.
	const sessionPending = $derived(!isReady() && !isLoginRoute);

	function handleChatClick() {
		chatDrawerOpen = true;
	}

	function handleChatClose() {
		chatDrawerOpen = false;
	}
</script>

{#if sessionPending}
	<!-- Session still resolving: render nothing rather than a page that would
	     fetch without a token. -->
{:else if showChrome}
	<div class="page">
		<Header onChatClick={handleChatClick} />
		<Sidebar />
		<ChatDrawer isOpen={chatDrawerOpen} onClose={handleChatClose} />
		<main class="page-content">
			{@render children()}
		</main>
	</div>
{:else}
	{@render children()}
{/if}
