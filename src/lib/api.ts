/**
 * The single place the frontend talks to the backend (PAT-419).
 *
 * Before this module, ~114 call sites across ~50 files called `fetch` directly
 * with the API base interpolated by hand. None of them carried a bearer token,
 * so the moment authentication was enforced every one of them returned 401.
 * Routing them through one function puts the base URL, the token, and the 401
 * refresh-and-retry in exactly one place.
 *
 * `apiFetch` deliberately keeps the `fetch` contract and returns a real
 * `Response`. The existing call sites are written against `response.ok` /
 * `response.json()`, so an axios-shaped return would mean rewriting the response
 * handling at every one of them - a far larger and riskier change than the
 * plumbing requires. `api` (the shared axios instance, with the bearer
 * interceptor installed by `installAuthInterceptor`) is exported for new code
 * that would rather use the axios idiom.
 */
import axios from 'axios';
import { API_BASE } from './config';
import { getAccessToken, refreshAccessToken, clearSession } from './auth.svelte';
import { installAuthInterceptor } from './apiClient';

// One shared axios instance, with the bearer interceptor already attached.
installAuthInterceptor();
export const api = axios;

/** Attach the current access token, preserving any headers the caller set. */
function withAuth(init: RequestInit): RequestInit {
	const token = getAccessToken();
	if (!token) return init;
	const headers = new Headers(init.headers);
	headers.set('Authorization', `Bearer ${token}`);
	return { ...init, headers };
}

function sendToLogin(): void {
	if (typeof window !== 'undefined' && window.location.pathname !== '/login') {
		window.location.href = '/login';
	}
}

/**
 * Call the backend. `path` is relative to the API base unless it is already an
 * absolute URL.
 *
 * A 401 triggers one refresh and one retry, so a request already in flight when
 * the access token expires still succeeds. If the refresh fails the session is
 * cleared and the user is sent to the login route.
 */
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
	const url = /^https?:\/\//i.test(path) ? path : `${API_BASE}${path}`;

	const first = await fetch(url, withAuth(init));
	if (first.status !== 401) return first;

	const token = await refreshAccessToken();
	if (!token) {
		clearSession();
		sendToLogin();
		return first;
	}

	// Exactly one retry. No loop is possible because this response is returned
	// as-is rather than being re-checked.
	return fetch(url, withAuth(init));
}
