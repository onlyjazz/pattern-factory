/**
 * Axios wiring for authenticated requests (PAT-419).
 *
 * The API client is `axios` imported directly by roughly 45 components, so
 * rather than editing each call site one request interceptor and one response
 * interceptor are installed here. The root layout calls installAuthInterceptor()
 * at module scope.
 *
 * That call is deliberately explicit rather than a bare `import './apiClient'`.
 * A side-effect-only import is a candidate for tree-shaking, and when it was
 * dropped the interceptors never registered: requests went out with no
 * Authorization header, every route answered 401, and nothing retried. Importing
 * a value and calling it cannot be optimised away.
 *
 * Behaviour:
 * - every request carries `Authorization: Bearer <access token>` when one is held;
 * - a 401 triggers one refresh and one retry, so a request already in flight when
 *   the access token expires still succeeds;
 * - if the refresh fails the session is cleared and the user is sent to /login.
 *
 * The refresh uses fetch rather than axios, so a 401 from our own API is never
 * confused with a failure from a provider.
 */
import axios, { type InternalAxiosRequestConfig } from 'axios';
import { getAccessToken, refreshAccessToken, clearSession } from './auth.svelte';

/** Marks a request that has already been retried, so it cannot loop. */
interface RetriableConfig extends InternalAxiosRequestConfig {
	__authRetried?: boolean;
}

let installed = false;

function setAuthHeader(config: InternalAxiosRequestConfig, token: string): void {
	config.headers.set('Authorization', `Bearer ${token}`);
}

/**
 * Register the interceptors. Idempotent, so calling it more than once (or from
 * both the server and the client module graph) registers exactly one pair.
 */
export function installAuthInterceptor(): void {
	if (installed) return;
	installed = true;

	axios.interceptors.request.use((config) => {
		const token = getAccessToken();
		if (token) {
			setAuthHeader(config, token);
		}
		return config;
	});

	axios.interceptors.response.use(
		(response) => response,
		async (error) => {
			const status = error?.response?.status;
			const config = error?.config as RetriableConfig | undefined;

			if (status !== 401 || !config || config.__authRetried) {
				return Promise.reject(error);
			}
			config.__authRetried = true;

			const token = await refreshAccessToken();
			if (!token) {
				clearSession();
				if (typeof window !== 'undefined' && window.location.pathname !== '/login') {
					window.location.href = '/login';
				}
				return Promise.reject(error);
			}

			setAuthHeader(config, token);
			return axios.request(config);
		}
	);
}
