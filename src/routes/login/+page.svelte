<script lang="ts">
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import {
		restoreSession,
		signInWithGitHub,
		isAuthenticated,
		getLastError
	} from '$lib/auth.svelte';

	let busy = $state(false);
	let error = $state('');

	onMount(async () => {
		// Returning from GitHub: settle the session, then continue into the app.
		await restoreSession();
		if (isAuthenticated()) {
			goto('/');
		}
	});

	async function handleGitHub() {
		error = '';
		busy = true;
		try {
			// Navigates to GitHub, so on success this never resolves.
			await signInWithGitHub();
		} catch (e) {
			error = e instanceof Error ? e.message : 'Sign-in could not be started.';
			busy = false;
		}
	}
</script>

<div class="login__panel">
	<div class="card login__card">
		<h1 class="heading heading_2">Pattern Factory</h1>
		<p class="help-text">Sign in to continue.</p>
		<div class="login__actions">
			<button
				type="button"
				class="button button_green button_blocked"
				onclick={handleGitHub}
				onkeydown={(e) => e.key === 'Enter' && handleGitHub()}
				disabled={busy}
			>
				{busy ? 'Redirecting to GitHub…' : 'Sign in with GitHub'}
			</button>
		</div>
		{#if error || getLastError()}
			<p class="message-error mt-sm">{error || getLastError()}</p>
		{/if}
	</div>
</div>
