/**
 * Frontend authentication (PAT-419).
 *
 * Identity is federated: GitHub sign-in is brokered by Supabase Auth, and the
 * resulting Supabase session is exchanged for this application's own token pair.
 * No GitHub client secret is held here - Supabase owns that half of the OAuth
 * dance, which is why the GitHub provider is configured in the Supabase
 * dashboard rather than in this project's environment.
 *
 * The access token lives in memory only. The refresh token goes in
 * sessionStorage, so a session survives a page reload but ends with the tab.
 *
 * Nothing in this file is trusted for authorization: the backend verifies every
 * token and resolves permissions from the database.
 */
import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import { API_BASE } from './config';

const REFRESH_TOKEN_KEY = 'pf.refresh_token';

export interface AuthUser {
	id: string;
	email: string;
	permission: string;
}

export interface AppSession {
	access_token: string;
	refresh_token: string;
	token_type: string;
	expires_in: number;
	user: AuthUser;
}

let accessToken = $state<string | null>(null);
let currentUser = $state<AuthUser | null>(null);
let sessionReady = $state(false);
// Surfaced on the login page. Swallowing this is what made a rejected token look
// like "the login page simply reloads".
let lastError = $state('');

let supabase: SupabaseClient | null = null;

function supabaseClient(): SupabaseClient {
	if (supabase) return supabase;

	const url = import.meta.env.VITE_SUPABASE_URL;
	const key = import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY;
	if (!url || !key) {
		throw new Error(
			'Supabase is not configured: set VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY'
		);
	}

	supabase = createClient(url, key, {
		auth: {
			// Tab-scoped, matching where the application refresh token lives.
			storage: sessionStorage,
			persistSession: true,
			// Supabase's token is only needed once, to exchange. Ours is what
			// gets refreshed.
			autoRefreshToken: false,
			detectSessionInUrl: true,
			flowType: 'pkce'
		}
	});
	return supabase;
}

/** True once the initial session check has finished. */
export function isReady(): boolean {
	return sessionReady;
}

/** Why the last session attempt failed, or ''. Reading this is reactive. */
export function getLastError(): string {
	return lastError;
}

/** The signed-in user, or null. Reading this inside a component is reactive. */
export function getUser(): AuthUser | null {
	return currentUser;
}

/** Whether a usable session is held. Reading this in a component is reactive. */
export function isAuthenticated(): boolean {
	return accessToken !== null && currentUser !== null;
}

/** The bearer token for API calls, or null. */
export function getAccessToken(): string | null {
	return accessToken;
}

/**
 * Append the access token to a WebSocket URL.
 *
 * A browser cannot set headers on a WebSocket handshake, so the token has to go
 * in the query string. The backend accepts it there for exactly this reason.
 */
export function authorizedWebSocketUrl(url: string): string {
	const token = accessToken;
	if (!token) return url;
	const separator = url.includes('?') ? '&' : '?';
	return `${url}${separator}token=${encodeURIComponent(token)}`;
}

function applySession(session: AppSession): void {
	accessToken = session.access_token;
	currentUser = session.user;
	sessionStorage.setItem(REFRESH_TOKEN_KEY, session.refresh_token);
}

/** Drop all local session state without calling the server. */
export function clearSession(): void {
	accessToken = null;
	currentUser = null;
	sessionStorage.removeItem(REFRESH_TOKEN_KEY);
}

/**
 * Begin the GitHub sign-in.
 *
 * This navigates away to GitHub and back to /login, so it does not resolve on
 * success - the session is picked up by restoreSession() on the way back.
 */
export async function signInWithGitHub(): Promise<void> {
	const { error } = await supabaseClient().auth.signInWithOAuth({
		provider: 'github',
		options: { redirectTo: `${window.location.origin}/login` }
	});
	if (error) throw error;
}

/** POST JSON to our own API. Uses fetch, not axios, to avoid the interceptor. */
async function postJson<T>(path: string, body: unknown): Promise<T | null> {
	const response = await fetch(`${API_BASE}${path}`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(body)
	});

	if (!response.ok) {
		let detail = `HTTP ${response.status}`;
		try {
			const parsed = (await response.json()) as { detail?: unknown };
			if (parsed?.detail) detail = String(parsed.detail);
		} catch {
			// Not JSON; keep the status line.
		}
		lastError = detail;
		console.warn(`[auth] ${path} failed: ${detail}`);
		return null;
	}

	lastError = '';
	return (await response.json()) as T;
}

/**
 * An error Supabase put in the URL when it refused the redirect, for example
 * `?error=access_denied&error_description=...`, or the same in the hash.
 */
function urlError(): string {
	if (typeof window === 'undefined') return '';
	const query = new URLSearchParams(window.location.search);
	const hash = new URLSearchParams(window.location.hash.replace(/^#/, ''));
	return (
		query.get('error_description') ??
		hash.get('error_description') ??
		query.get('error') ??
		hash.get('error') ??
		''
	);
}

/**
 * Resolve a session on page load.
 *
 * Tries the stored refresh token first - the ordinary reload path - and falls
 * back to exchanging a Supabase session left behind by the OAuth redirect.
 */
export async function restoreSession(): Promise<void> {
	if (sessionReady) return;

	try {
		// Supabase reports a refused redirect here rather than in a response body.
		const providerError = urlError();
		if (providerError) {
			lastError = providerError;
			console.warn(`[auth] provider error: ${providerError}`);
			return;
		}

		const stored = sessionStorage.getItem(REFRESH_TOKEN_KEY);
		if (stored) {
			const refreshed = await postJson<AppSession>('/auth/refresh', {
				refresh_token: stored
			});
			if (refreshed) {
				applySession(refreshed);
				return;
			}
			// The stored token is spent or revoked; fall through to Supabase.
			sessionStorage.removeItem(REFRESH_TOKEN_KEY);
		}

		const { data } = await supabaseClient().auth.getSession();
		const supabaseToken = data.session?.access_token;
		if (supabaseToken) {
			const exchanged = await postJson<AppSession>('/auth/supabase', {
				access_token: supabaseToken
			});
			if (exchanged) {
				applySession(exchanged);
				// The Supabase session has done its job; keep only ours.
				await supabaseClient().auth.signOut();
			}
		}
	} catch (error) {
		console.warn('Session restore failed:', error);
	} finally {
		sessionReady = true;
	}
}

/**
 * Exchange the stored refresh token for a new pair.
 *
 * Returns the new access token, or null when the session can no longer be
 * renewed. The backend revokes the presented token as part of the exchange, so
 * a replayed token fails.
 */
export async function refreshAccessToken(): Promise<string | null> {
	const stored = sessionStorage.getItem(REFRESH_TOKEN_KEY);
	if (!stored) return null;

	const refreshed = await postJson<AppSession>('/auth/refresh', {
		refresh_token: stored
	});
	if (!refreshed) {
		clearSession();
		return null;
	}
	applySession(refreshed);
	return refreshed.access_token;
}

/** Revoke the session server-side, then clear local state. */
export async function signOut(): Promise<void> {
	const stored = sessionStorage.getItem(REFRESH_TOKEN_KEY);
	if (stored) {
		await postJson('/auth/logout', { refresh_token: stored });
	}
	clearSession();
}
