(() => {
    const $ = (id) => document.getElementById(id);
    const state = { timer: null, searching: null, loading: false };
    const message = (text) => {
        const element = $('monitorMessage');
        element.textContent = text;
        element.classList.toggle('visible', Boolean(text));
    };

    function renderStats(stats) {
        for (const [key, id] of Object.entries({
            total: 'statTotal',
            select: 'statSelect',
            insert: 'statInsert',
            update: 'statUpdate',
            delete: 'statDelete',
            success: 'statSuccess',
            failed: 'statFailed',
        })) {
            $(id).textContent = stats[key] ?? 0;
        }
    }

    function renderLogs(logs) {
        const feed = $('sqlFeed');
        $('visibleCount').textContent = logs.length;
        feed.replaceChildren();
        if (!logs.length) {
            const empty = document.createElement('p');
            empty.className = 'sql-empty';
            empty.textContent = 'No matching queries recorded yet. Use ParkWise to generate SQL activity.';
            feed.appendChild(empty);
            return;
        }

        logs.forEach((entry) => {
            const card = document.createElement('article');
            card.className = `sql-entry${entry.status === 'FAILED' ? ' failed' : ''}`;

            const header = document.createElement('div');
            header.className = 'sql-entry-head';
            const type = document.createElement('span');
            type.className = 'sql-entry-type';
            type.textContent = entry.query_type;
            const status = document.createElement('span');
            status.className = 'sql-entry-status';
            status.textContent = entry.status;
            const duration = document.createElement('span');
            duration.className = 'sql-entry-meta';
            duration.textContent = `${Number(entry.duration_ms).toFixed(2)} ms`;
            const operation = document.createElement('span');
            operation.className = 'sql-entry-meta';
            operation.textContent = entry.operation;
            const timestamp = document.createElement('time');
            timestamp.dateTime = entry.timestamp;
            timestamp.textContent = new Date(entry.timestamp).toLocaleString();
            header.append(type, status, duration, operation, timestamp);

            const query = document.createElement('pre');
            query.textContent = entry.sql;
            card.append(header, query);
            if (entry.error) {
                const error = document.createElement('p');
                error.className = 'sql-entry-error';
                error.textContent = `Database error: ${entry.error}`;
                card.appendChild(error);
            }
            feed.appendChild(card);
        });
    }

    async function fetchLogs() {
        if (state.loading) return;
        state.loading = true;
        const params = new URLSearchParams({
            type: $('typeFilter').value,
            status: $('statusFilter').value,
            search: $('searchFilter').value,
            limit: '200',
        });
        try {
            const response = await fetch(`/api/admin/sql-logs?${params}`, {
                credentials: 'same-origin',
                headers: { Accept: 'application/json' },
            });
            const data = await response.json();
            if (!response.ok || !data.success) {
                throw new Error(data.message || `Could not load SQL logs (${response.status}).`);
            }
            message('');
            renderStats(data.stats);
            renderLogs(data.logs);
            $('lastUpdated').textContent = `Updated ${new Date().toLocaleTimeString()}`;
        } catch (error) {
            message(error.message || 'Could not load SQL logs.');
        } finally {
            state.loading = false;
        }
    }

    function scheduleSearch() {
        clearTimeout(state.searching);
        state.searching = setTimeout(fetchLogs, 250);
    }

    $('typeFilter').addEventListener('change', fetchLogs);
    $('statusFilter').addEventListener('change', fetchLogs);
    $('searchFilter').addEventListener('input', scheduleSearch);
    $('refreshLogs').addEventListener('click', fetchLogs);
    $('autoRefresh').addEventListener('change', (event) => {
        clearInterval(state.timer);
        state.timer = event.target.checked ? setInterval(fetchLogs, 2000) : null;
    });
    $('clearLogs').addEventListener('click', async () => {
        if (!window.confirm('Clear all SQL monitor logs and reset the counters?')) return;
        try {
            const response = await fetch('/api/admin/sql-logs/clear', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { Accept: 'application/json' },
            });
            const data = await response.json();
            if (!response.ok || !data.success) {
                throw new Error(data.message || `Could not clear SQL logs (${response.status}).`);
            }
            message('');
            await fetchLogs();
        } catch (error) {
            message(error.message || 'Could not clear SQL logs.');
        }
    });

    fetchLogs();
    state.timer = setInterval(fetchLogs, 2000);
})();
