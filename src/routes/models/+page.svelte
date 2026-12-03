<script lang="ts">
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { globalSearch } from '$lib/searchStore';
	import { modeStore } from '$lib/modeStore';
	import type { Model } from '$lib/db';
import { formatDate } from '$lib/formatDate';
import { API_BASE } from '$lib/config';
	
	let models: Model[] = [];
	let loading = true;
	let error: string | null = null;
	let addModalError: string | null = null;
	
	let filteredModels: Model[] = [];
	let showAddModal = false;
	let newModel: Partial<Model> = { 
		name: '', 
		version: '',
		author: '',
		company: '',
		category: '',
		keywords: '',
		description: ''
	};
	
	let sortField: keyof Model | null = null;
	let sortDirection: 'asc' | 'desc' = 'asc';
	
	let showProductModal = false;
	let selectedProduct: any = null;
	let productModalLoading = false;
	let productModalError: string | null = null;
	
	const apiBase = API_BASE;
	
	function formatUSD(value: number | null | undefined): string {
		if (!value) return '-';
		return new Intl.NumberFormat('en-US', {
			style: 'currency',
			currency: 'USD',
			minimumFractionDigits: 0,
			maximumFractionDigits: 0
		}).format(value);
	}
	
	onMount(async () => {
		try {
			const response = await fetch(`${apiBase}/models`);
			if (!response.ok) throw new Error('Failed to fetch models');
			const data = await response.json();
			models = data.map((m: any) => ({ ...m, id: m.id }));
			filterModels();
		} catch (e) {
			error = e instanceof Error ? e.message : 'Unknown error';
		} finally {
			loading = false;
		}
	});
	
	function filterModels() {
		filteredModels = models.filter(m => {
			const matchesSearch = m.name.toLowerCase().includes($globalSearch.toLowerCase()) ||
				(m.description?.toLowerCase().includes($globalSearch.toLowerCase())) ||
				(m.author?.toLowerCase().includes($globalSearch.toLowerCase())) ||
				(m.company?.toLowerCase().includes($globalSearch.toLowerCase())) ||
				(m.org_name?.toLowerCase().includes($globalSearch.toLowerCase())) ||
				(m.intended_use?.toLowerCase().includes($globalSearch.toLowerCase()));
			return matchesSearch;
		});
		sortModels();
	}
	
	function sortModels() {
		const activeId = $modeStore.activeModel;
		// Always pin the active model to the top of the list, regardless of
		// which column the user has clicked to sort by. The remaining models
		// follow the user's sort selection (or API order when no sort chosen).
		const active = filteredModels.filter(m => m.id === activeId);
		const rest = filteredModels.filter(m => m.id !== activeId);

		if (sortField !== null) {
			const field = sortField; // capture for closure
			rest.sort((a, b) => {
				const aVal = a[field] || '';
				const bVal = b[field] || '';
				const comparison = String(aVal).localeCompare(String(bVal));
				return sortDirection === 'asc' ? comparison : -comparison;
			});
		}

		filteredModels = [...active, ...rest];
	}
	
	function toggleSort(field: keyof Model) {
		if (sortField === field) {
			sortDirection = sortDirection === 'asc' ? 'desc' : 'asc';
		} else {
			sortField = field;
			sortDirection = 'asc';
		}
		sortModels();
	}
	
	$: if (models) filterModels();
	$: if ($globalSearch !== undefined) filterModels();
	// Re-apply the active-model pin when the active model changes
	$: if ($modeStore.activeModel !== undefined) filterModels();
	
	function closeAddModal() {
		showAddModal = false;
		newModel = { 
			name: '', 
			version: '',
			author: '',
			company: '',
			category: '',
			keywords: '',
			description: ''
		};
		addModalError = null;
	}
	
	async function handleCreate() {
		try {
			addModalError = null;
			if (!newModel.name) {
				addModalError = 'Model name is required';
				return;
			}
			const response = await fetch(`${apiBase}/models`, {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({
					name: newModel.name,
					version: newModel.version || null,
					author: newModel.author || null,
					company: newModel.company || null,
					category: newModel.category || null,
					keywords: newModel.keywords || null,
					description: newModel.description || null
				})
			});
			if (!response.ok) throw new Error('Failed to create model');
			const created = await response.json();
			models = [...models, created];
			filterModels();
			closeAddModal();
		} catch (e) {
			addModalError = e instanceof Error ? e.message : 'Failed to create model';
		}
	}
	
	async function handleActivate(modelId: number, modelName?: string) {
		try {
			error = null;
			const response = await fetch(`${apiBase}/models/${modelId}/activate`, {
				method: 'POST'
			});
			if (!response.ok) throw new Error('Failed to activate model');
			// Update mode store to reflect active model with name
			modeStore.setActiveModel(modelId, modelName || null);
			// Navigate to model-risk page with model_id parameter
			await goto(`/model-risk/${modelId}`);
		} catch (e) {
			error = e instanceof Error ? e.message : 'Failed to activate model';
		}
	}
	
	async function handleDelete(modelId: number) {
		if (!confirm('Are you sure you want to delete this model? All associated data will be deleted.')) return;
		
		try {
			const response = await fetch(`${apiBase}/models/${modelId}`, {
				method: 'DELETE'
			});
			
			if (!response.ok) throw new Error('Failed to delete model');
			models = models.filter(m => m.id !== modelId);
			filterModels();
		} catch (e) {
			error = e instanceof Error ? e.message : 'Failed to delete model';
		}
	}
	
	async function handleProductIdClick(productId: number | null | undefined, e: Event) {
		if (!productId) return;
		e.stopPropagation();
		
		try {
			productModalError = null;
			productModalLoading = true;
			const response = await fetch(`${apiBase}/products/${productId}`);
			if (!response.ok) throw new Error('Failed to fetch product');
			let product = await response.json();
			
			// Fetch org data if org_id exists
			if (product.org_id) {
				try {
					const orgResponse = await fetch(`${apiBase}/orgs/${product.org_id}`);
					if (orgResponse.ok) {
						const orgData = await orgResponse.json();
						product = { ...product, org: orgData };
					}
				} catch (orgError) {
					console.warn('Failed to fetch org data:', orgError);
				}
			}
			
			selectedProduct = product;
			showProductModal = true;
		} catch (e) {
			productModalError = e instanceof Error ? e.message : 'Failed to load product';
		} finally {
			productModalLoading = false;
		}
	}
	
	function closeProductModal() {
		showProductModal = false;
		selectedProduct = null;
		productModalError = null;
	}

</script>

<!-- PAGE HEADER -->
<div id="application-content-area">
	<div class="page-title">
		<button class="button button_green" onclick={() => (showAddModal = true)}>
			Add Model
		</button>
		<h1 class="heading heading_1">Models</h1>
	</div>

	{#if error}
		<div class="message message-error error-margin-v">Error: {error}</div>
	{/if}

	<div class="grid-row">
		<!-- FULL WIDTH TABLE -->
		<div class="grid-col grid-col_24">
			<div class="studies card">
				<div class="card-header">
					<div class="heading heading_3">Model Library</div>
				</div>

				{#if loading}
					<div class="message">Loading models...</div>
				{:else if error && filteredModels.length === 0}
					<div class="message">Failed to load models</div>
				{:else if filteredModels.length === 0}
					<div class="message">No models found</div>
				{:else}
					<div class="table">
						<table>
						<thead>
							<tr>
								<th class="tal sortable" class:sorted-asc={sortField === 'name' && sortDirection === 'asc'} class:sorted-desc={sortField === 'name' && sortDirection === 'desc'} onclick={() => toggleSort('name')}>
									Name
								</th>
								<th class="tal sortable" class:sorted-asc={sortField === 'updated_at' && sortDirection === 'asc'} class:sorted-desc={sortField === 'updated_at' && sortDirection === 'desc'} onclick={() => toggleSort('updated_at')}>
									Updated
								</th>
								<th class="tal sortable" class:sorted-asc={sortField === 'version' && sortDirection === 'asc'} class:sorted-desc={sortField === 'version' && sortDirection === 'desc'} onclick={() => toggleSort('version')}>
									Version
								</th>
								<th class="tal sortable" class:sorted-asc={sortField === 'org_name' && sortDirection === 'asc'} class:sorted-desc={sortField === 'org_name' && sortDirection === 'desc'} onclick={() => toggleSort('org_name')}>
									Organization
								</th>
								<th class="tal sortable" class:sorted-asc={sortField === 'intended_use' && sortDirection === 'asc'} class:sorted-desc={sortField === 'intended_use' && sortDirection === 'desc'} onclick={() => toggleSort('intended_use')}>
									Intended Use
								</th>
								<th class="tal sortable" class:sorted-asc={sortField === 'product_id' && sortDirection === 'asc'} class:sorted-desc={sortField === 'product_id' && sortDirection === 'desc'} onclick={() => toggleSort('product_id')}>
									Details
								</th>
								<th class="tar">Actions</th>
							</tr>
						</thead>

							<tbody>
								{#each filteredModels as m (m.id)}
									<tr class="model-row clickable" class:active-model={$modeStore.activeModel === m.id} onclick={() => handleActivate(m.id, m.name)}>
										<td class="tal"><strong>{m.name}</strong></td>
										<td class="tal">{formatDate(m.updated_at) || '-'}</td>
										<td class="tal">{m.version || '-'}</td>
										<td class="tal">{m.org_name || '-'}</td>
										<td class="tal">{m.intended_use || '-'}</td>
										<td class="tal">
											{#if m.product_id}
												<button
													type="button"
													class="product-id-link"
													onclick={(e) => handleProductIdClick(m.product_id, e)}
													title="View product details"
												>
													{m.product_id}
												</button>
											{:else}
												-
											{/if}
										</td>

										<td class="tar" onclick={(e) => e.stopPropagation()}>
											<a href="/models/{m.id}/edit" class="button button_small" title="Edit">✎</a>
											<button class="button button_small" onclick={() => handleDelete(m.id)} title="Delete">🗑</button>
										</td>
									</tr>
								{/each}
							</tbody>
						</table>
					</div>
				{/if}
			</div>
		</div>
	</div>
</div> <!-- end application-content-area -->

<!-- ADD MODAL -->
{#if showAddModal}
	<div class="modal-overlay" onclick={closeAddModal} onkeydown={(e) => e.key === 'Escape' && closeAddModal()} role="presentation">
		<div class="modal-content" role="dialog" aria-labelledby="add-modal-title" tabindex="0" onclick={(e) => e.stopPropagation()} onkeydown={(e) => e.stopPropagation()}>
			<div class="modal-header">
				<h2 id="add-modal-title" class="heading heading_2">Add Model</h2>
				<button
					type="button"
					class="modal-close"
					onclick={closeAddModal}
					title="Close"
				>
					×
				</button>
			</div>

			<div class="modal-body">
				{#if addModalError}
					<div class="message message-error error-margin">Error: {addModalError}</div>
				{/if}
				<form onsubmit={(e) => {
					e.preventDefault();
					handleCreate();
				}}>
					<div class="input">
						<input
							id="add-name"
							type="text"
							bind:value={newModel.name}
							class="input__text"
							class:input__text_changed={newModel.name && newModel.name.length > 0}
							placeholder=""
							required
						/>
						<label for="add-name" class="input__label">Name *</label>
					</div>

					<div class="input">
						<input
							id="add-version"
							type="text"
							bind:value={newModel.version}
							class="input__text"
							class:input__text_changed={newModel.version && newModel.version.length > 0}
						/>
						<label for="add-version" class="input__label">Version</label>
					</div>

					<div class="input">
						<input
							id="add-author"
							type="text"
							bind:value={newModel.author}
							class="input__text"
							class:input__text_changed={newModel.author && newModel.author.length > 0}
						/>
						<label for="add-author" class="input__label">Author</label>
					</div>

					<div class="input">
						<input
							id="add-company"
							type="text"
							bind:value={newModel.company}
							class="input__text"
							class:input__text_changed={newModel.company && newModel.company.length > 0}
						/>
						<label for="add-company" class="input__label">Company</label>
					</div>

					<div class="input">
						<input
							id="add-category"
							type="text"
							bind:value={newModel.category}
							class="input__text"
							class:input__text_changed={newModel.category && newModel.category.length > 0}
						/>
						<label for="add-category" class="input__label">Category</label>
					</div>

					<div class="input">
						<input
							id="add-keywords"
							type="text"
							bind:value={newModel.keywords}
							class="input__text"
							class:input__text_changed={newModel.keywords && newModel.keywords.length > 0}
						/>
						<label for="add-keywords" class="input__label">Keywords</label>
					</div>

					<div class="input">
						<textarea
							id="add-description"
							bind:value={newModel.description}
							class="input__text"
							class:input__text_changed={newModel.description && newModel.description.length > 0}
							rows="4"
						></textarea>
						<label for="add-description" class="input__label">Description</label>
					</div>

					<div class="modal-footer">
						<button
							type="button"
							class="button button_secondary"
							onclick={closeAddModal}
						>
							Cancel
						</button>
						<button type="submit" class="button button_green">
							Create
						</button>
					</div>
				</form>
			</div>
		</div>
	</div>
{/if}

<!-- PRODUCT MODAL -->
{#if showProductModal}
	<div class="modal-overlay" onclick={closeProductModal} onkeydown={(e) => e.key === 'Escape' && closeProductModal()} role="presentation">
		<div class="modal-content" role="dialog" aria-labelledby="product-modal-title" tabindex="0" onclick={(e) => e.stopPropagation()} onkeydown={(e) => e.stopPropagation()}>
			<div class="modal-header">
				<h2 id="product-modal-title" class="heading heading_2">Product Details</h2>
				<button
					type="button"
					class="modal-close"
					onclick={closeProductModal}
					title="Close"
				>
					×
				</button>
			</div>

			<div class="modal-body">
				{#if productModalLoading}
					<div class="message">Loading product details...</div>
				{:else if productModalError}
					<div class="message message-error error-margin">Error: {productModalError}</div>
				{:else if selectedProduct}
					<div class="product-details">
						<div class="detail-field">
							<label for="submission-number">Submission Number</label>
							<p id="submission-number">{selectedProduct.submission_number || '-'}</p>
						</div>
						<div class="detail-field">
							<label for="company">Company</label>
							<p id="company">{selectedProduct.company || '-'}</p>
						</div>
						<div class="detail-field full">
							<label for="device-description">Device Description</label>
							<p id="device-description">{selectedProduct.device_description || '-'}</p>
						</div>
						<div class="detail-field full">
							<label for="intended-use">Intended Use</label>
							<p id="intended-use">{selectedProduct.intended_use || '-'}</p>
						</div>
						<div class="detail-field full">
							<label for="superiority">Superiority</label>
							<p id="superiority">{selectedProduct.superiority || '-'}</p>
						</div>
						{#if selectedProduct.org}
							<div class="detail-field">
								<label for="funding">Funding</label>
								<p id="funding">{formatUSD(selectedProduct.org.funding)}</p>
							</div>
							<div class="detail-field">
								<label for="estimated-annual-sales">Estimated Annual Sales</label>
								<p id="estimated-annual-sales">{formatUSD(selectedProduct.org.estimated_annual_sales)}</p>
							</div>
							<div class="detail-field">
								<label for="size">Size (Valuation)</label>
								<p id="size">{formatUSD(selectedProduct.org.size)}</p>
							</div>
						{/if}
					</div>
				{/if}
			</div>

			<div class="modal-footer">
				<button
					type="button"
					class="button button_secondary"
					onclick={closeProductModal}
				>
					Close
				</button>
			</div>
		</div>
	</div>
{/if}

<style>
	:global(.button_small) {
		background: none !important;
		border: none !important;
		padding: 4px 8px !important;
		cursor: pointer !important;
		font-size: 18px !important;
		color: #666 !important;
		vertical-align: top !important;
		line-height: 1 !important;
		box-shadow: none !important;
		margin-right: 0.5rem;
	}

	:global(.button_small:hover) {
		color: #333 !important;
		background: none !important;
	}

	:global(.modal-overlay) {
		position: fixed;
		top: 0;
		left: 0;
		right: 0;
		bottom: 0;
		background: rgba(0, 0, 0, 0.5);
		display: flex;
		align-items: center;
		justify-content: center;
		z-index: 1000;
	}

	:global(.modal-content) {
		background: white;
		border-radius: 8px;
		box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
		max-width: 600px;
		width: 90%;
		max-height: 80vh;
		display: flex;
		flex-direction: column;
		overflow: hidden;
	}

	:global(.modal-header) {
		display: flex;
		justify-content: space-between;
		align-items: center;
		padding: 20px;
		border-bottom: 1px solid #eee;
	}

	:global(.modal-close) {
		background: none;
		border: none;
		font-size: 24px;
		cursor: pointer;
		color: #666;
		padding: 0;
		width: 30px;
		height: 30px;
		display: flex;
		align-items: center;
		justify-content: center;
	}

	:global(.modal-close:hover) {
		color: #333;
	}

	:global(.modal-body) {
		padding: 20px;
		overflow-y: auto;
		flex: 1;
		min-height: 0;
	}

	:global(.modal-body form) {
		display: flex;
		flex-direction: column;
		gap: 20px;
	}

	:global(.modal-footer) {
		display: flex;
		gap: 10px;
		justify-content: flex-end;
		padding: 20px;
		border-top: 1px solid #eee;
		flex-shrink: 0;
		background: white;
	}

	.card-header {
		display: flex;
		justify-content: space-between;
		align-items: center;
		margin-bottom: 1rem;
	}

	:global(.model-row) {
		transition: background-color 0.2s ease;
	}

	:global(.model-row.clickable) {
		cursor: pointer;
	}

	:global(.model-row.clickable:hover) {
		background-color: #f5f5f5;
	}

	:global(.model-row.active-model) {
		background-color: #e8f5e9;
		font-weight: 500;
	}

	:global(.model-row.active-model:hover) {
		background-color: #c8e6c9;
	}

	th.sortable {
		cursor: pointer;
		user-select: none;
		position: relative;
	}

	th.sortable:hover {
		background-color: #f0f0f0;
	}

	th.sortable::after {
		content: ' ↕';
		opacity: 0.4;
		font-size: 0.85em;
	}

	th.sortable.sorted-asc::after {
		content: ' ▲';
		opacity: 1;
		color: #0066cc;
	}

	th.sortable.sorted-desc::after {
		content: ' ▼';
		opacity: 1;
		color: #0066cc;
	}

	:global(.input__text) {
		width: 100%;
	}

	textarea.input__text {
		font-family: inherit;
		resize: vertical;
	}

	.product-id-link {
		color: #0066cc;
		cursor: pointer;
		text-decoration: underline;
	}

	.product-details {
		display: flex;
		flex-direction: column;
		gap: 20px;
	}

	.product-details .detail-field {
		display: grid;
		grid-template-columns: 150px 1fr;
		align-items: flex-start;
		gap: 10px;
	}

	.product-details .detail-field.full {
		grid-column: 1 / -1;
		grid-template-columns: 150px 1fr;
	}

	.product-details label {
		font-weight: 600;
		color: #333;
	}

	.product-details p {
		margin: 0;
		color: #666;
		line-height: 1.4;
		word-wrap: break-word;
	}
</style>
