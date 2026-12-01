const express = require('express');
const http = require('http');
const WebSocket = require('ws');
const path = require('path');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const net = require('net');
const tls = require('tls');

// Load .env from server directory or project root if present (without overriding real env vars)
function loadLocalEnvFiles() {
    const candidates = [path.join(__dirname, '.env'), path.join(__dirname, '..', '.env')];
    for (const envPath of candidates) {
        if (!fs.existsSync(envPath)) continue;
        try {
            const lines = fs.readFileSync(envPath, 'utf8').split(/\r?\n/);
            for (const raw of lines) {
                const line = raw.trim();
                if (!line || line.startsWith('#')) continue;
                const eqIdx = line.indexOf('=');
                if (eqIdx <= 0) continue;
                const key = line.slice(0, eqIdx).trim();
                let val = line.slice(eqIdx + 1).trim();
                if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
                    val = val.slice(1, -1);
                }
                if (key && process.env[key] === undefined) {
                    process.env[key] = val;
                }
            }
        } catch (e) {
            console.error(`Failed to parse ${envPath}:`, e);
        }
    }
}
loadLocalEnvFiles();

const app = express();
app.set('trust proxy', 1);
const server = http.createServer(app);
const wss = new WebSocket.Server({ server });

const PORT = process.env.PORT || 3030;

app.use(express.json({ limit: '2mb' }));
app.use(express.static(path.join(__dirname, 'public')));

// ----------------------------------------------------
// Password Hashing & Constant-Time Helpers
// ----------------------------------------------------
function hashPassword(plain) {
    const salt = crypto.randomBytes(16).toString('hex');
    const derived = crypto.scryptSync(String(plain), salt, 64).toString('hex');
    return `scrypt:${salt}:${derived}`;
}

function verifyPassword(plain, stored) {
    if (!plain || !stored) return false;
    if (typeof stored === 'string' && stored.startsWith('scrypt:')) {
        const parts = stored.split(':');
        if (parts.length !== 3) return false;
        const [, salt, hexHash] = parts;
        const derived = crypto.scryptSync(String(plain), salt, 64);
        const expected = Buffer.from(hexHash, 'hex');
        if (derived.length !== expected.length) return false;
        return crypto.timingSafeEqual(derived, expected);
    }
    return String(plain) === String(stored);
}

function sanitizeHost(rawHost) {
    const clean = String(rawHost || '').replace(/[^a-zA-Z0-9.:[\]-]/g, '');
    return clean || `127.0.0.1:${PORT}`;
}

function sanitizeToken(rawToken) {
    return String(rawToken || '').replace(/[^a-zA-Z0-9_-]/g, '');
}

// ----------------------------------------------------
// Persistent Users, Tokens & Audit Storage
// ----------------------------------------------------
const usersFilePath = path.join(__dirname, 'users.json');
const tokensFilePath = path.join(__dirname, 'tokens.json');
let users = [];
let agentTokens = [];

function loadUsersFromDisk() {
    try {
        if (fs.existsSync(usersFilePath)) {
            const raw = fs.readFileSync(usersFilePath, 'utf8');
            users = JSON.parse(raw);
            let upgraded = false;
            for (const u of users) {
                if (u.password && !String(u.password).startsWith('scrypt:')) {
                    u.password = hashPassword(u.password);
                    upgraded = true;
                }
                if (typeof u.onDuty !== 'boolean') {
                    u.onDuty = true;
                    u.dutyUpdatedAt = u.createdAt || new Date().toISOString();
                    upgraded = true;
                }
            }
            if (upgraded) saveUsersToDisk();
            console.log(`[FleetDeck Hub] Loaded ${users.length} user(s) from users.json`);
            return;
        }
    } catch (e) {
        console.error('Failed to load users from users.json:', e);
    }

    const adminUser = (process.env.FLEETDECK_ADMIN_USER || 'admin').trim();
    const adminEmail = (process.env.FLEETDECK_ADMIN_EMAIL || 'admin@localhost').trim().toLowerCase();
    const generatedPass = process.env.FLEETDECK_ADMIN_PASS || crypto.randomBytes(12).toString('base64url');
    const now = new Date().toISOString();
    users = [
        {
            id: 'usr-' + crypto.randomUUID().slice(0, 8),
            username: adminUser,
            name: adminUser,
            email: adminEmail,
            password: hashPassword(generatedPass),
            role: 'admin',
            avatar: adminUser.slice(0, 2).toUpperCase() || 'AD',
            onDuty: true,
            dutyUpdatedAt: now,
            createdAt: now
        }
    ];
    saveUsersToDisk();
    if (!process.env.FLEETDECK_ADMIN_PASS) {
        console.log(`[FleetDeck Hub] Initialized default admin -> username: ${adminUser} | password: ${generatedPass}`);
    }
}

function toSafeUser(u) {
    return {
        id: u.id,
        username: u.username || u.name,
        name: u.name,
        email: u.email,
        role: u.role,
        avatar: u.avatar,
        onDuty: u.onDuty !== false,
        dutyUpdatedAt: u.dutyUpdatedAt || u.createdAt,
        createdAt: u.createdAt
    };
}

function isUserOnDuty(userId) {
    const live = users.find(u => u.id === userId);
    return Boolean(live && live.onDuty !== false);
}

function getOnDutyEmailRecipients() {
    const seen = new Set();
    const list = [];
    for (const u of users) {
        if (u.onDuty === false) continue;
        const em = String(u.email || '').trim().toLowerCase();
        if (!em || !em.includes('@') || seen.has(em)) continue;
        seen.add(em);
        list.push(em);
    }
    return list;
}

function saveUsersToDisk() {
    try {
        fs.writeFileSync(usersFilePath, JSON.stringify(users, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save users to disk:', e);
    }
}

function loadTokensFromDisk() {
    try {
        if (fs.existsSync(tokensFilePath)) {
            const raw = fs.readFileSync(tokensFilePath, 'utf8');
            agentTokens = JSON.parse(raw);
            console.log(`[FleetDeck Hub] Loaded ${agentTokens.length} enrollment token(s) from tokens.json`);
            return;
        }
    } catch (e) {
        console.error('Failed to load tokens from tokens.json:', e);
    }

    const initialToken = process.env.FLEETDECK_DEFAULT_TOKEN || ('fldk_live_' + crypto.randomBytes(16).toString('hex'));
    agentTokens = [
        {
            id: 'tok-default-01',
            name: 'Default Fleet Enrollment Key',
            token: initialToken,
            createdAt: new Date().toISOString(),
            createdBy: users[0] ? users[0].name : 'system',
            uses: 0
        }
    ];
    saveTokensToDisk();
}

function saveTokensToDisk() {
    try {
        fs.writeFileSync(tokensFilePath, JSON.stringify(agentTokens, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save tokens to disk:', e);
    }
}

loadUsersFromDisk();
loadTokensFromDisk();

const sessionsFilePath = path.join(__dirname, 'sessions.json');
const SESSION_TTL_MS = Math.max(1, Number(process.env.FLEETDECK_SESSION_TTL_DAYS || 30)) * 24 * 60 * 60 * 1000;
const sessions = new Map(); // token -> { user, expiresAt }

function saveSessionsToDisk() {
    try {
        const obj = {};
        const now = Date.now();
        for (const [token, sess] of sessions.entries()) {
            if (!sess.expiresAt || now <= sess.expiresAt) {
                obj[token] = sess;
            }
        }
        const tmpPath = sessionsFilePath + '.tmp';
        fs.writeFileSync(tmpPath, JSON.stringify(obj, null, 2), 'utf8');
        fs.renameSync(tmpPath, sessionsFilePath);
    } catch (e) {
        console.error('Failed to save sessions to disk:', e);
    }
}

function loadSessionsFromDisk() {
    try {
        if (!fs.existsSync(sessionsFilePath)) return;
        const raw = fs.readFileSync(sessionsFilePath, 'utf8');
        const obj = JSON.parse(raw);
        const now = Date.now();
        let pruned = false;
        for (const [token, sess] of Object.entries(obj || {})) {
            if (!sess || !sess.user || (sess.expiresAt && now > sess.expiresAt)) {
                pruned = true;
                continue;
            }
            const liveUser = users.find(u => u.id === sess.user.id);
            if (!liveUser) {
                pruned = true;
                continue;
            }
            sessions.set(token, {
                user: {
                    id: liveUser.id,
                    username: liveUser.username || liveUser.name,
                    name: liveUser.name,
                    email: liveUser.email,
                    role: liveUser.role,
                    avatar: liveUser.avatar
                },
                expiresAt: sess.expiresAt
            });
        }
        if (pruned) saveSessionsToDisk();
        console.log(`[FleetDeck Hub] Loaded ${sessions.size} persistent session(s) from disk.`);
    } catch (e) {
        console.error('Failed to load sessions from sessions.json:', e);
    }
}

loadSessionsFromDisk();

const loginAttempts = new Map(); // ip -> { count, resetAt }
const LOGIN_WINDOW_MS = 5 * 60 * 1000;
const LOGIN_MAX_FAILURES = 15;

const auditLogs = [];

// Helper: Record Audit Log
function logAudit(actor, event, target, details) {
    auditLogs.unshift({
        id: 'log-' + crypto.randomUUID().slice(0, 8),
        timestamp: new Date().toISOString(),
        actor,
        event,
        target,
        details
    });
    if (auditLogs.length > 200) auditLogs.pop();
}

// ----------------------------------------------------
// Authentication & RBAC Middleware
// ----------------------------------------------------
function getBearerToken(req) {
    const authHeader = req.headers.authorization;
    if (authHeader && authHeader.startsWith('Bearer ')) {
        return authHeader.substring(7);
    }
    return req.query.token || null;
}

function authMiddleware(req, res, next) {
    const token = getBearerToken(req);
    if (!token || !sessions.has(token)) {
        return res.status(401).json({ error: 'Unauthorized: Valid session token required' });
    }
    const sess = sessions.get(token);
    if (sess.expiresAt && Date.now() > sess.expiresAt) {
        sessions.delete(token);
        saveSessionsToDisk();
        return res.status(401).json({ error: 'Unauthorized: Session expired' });
    }
    const live = users.find(u => u.id === sess.user.id);
    if (live) sess.user = toSafeUser(live);
    req.user = sess.user;
    next();
}

function adminOnlyMiddleware(req, res, next) {
    if (!req.user || req.user.role !== 'admin') {
        return res.status(403).json({ 
            error: 'Forbidden: Access to /admin panel restricted to Administrators only' 
        });
    }
    next();
}

// ----------------------------------------------------
// REST Endpoints: Auth
// ----------------------------------------------------
app.post('/api/auth/login', (req, res) => {
    const clientIp = req.ip || (req.socket && req.socket.remoteAddress) || 'unknown';
    const now = Date.now();
    const record = loginAttempts.get(clientIp);
    if (record && now < record.resetAt && record.count >= LOGIN_MAX_FAILURES) {
        return res.status(429).json({ error: 'Too many failed login attempts. Try again in a few minutes.' });
    }

    const identifier = (req.body.email || req.body.username || req.body.login || '').toString().trim().toLowerCase();
    const password = req.body.password;

    if (!identifier || !password) {
        return res.status(400).json({ error: 'Username/Email and password are required' });
    }

    const user = users.find(u =>
        (u.username && u.username.toLowerCase() === identifier) ||
        (u.email && u.email.toLowerCase() === identifier) ||
        (u.name && u.name.toLowerCase() === identifier)
    );

    if (!user || !verifyPassword(password, user.password)) {
        const entry = (record && now < record.resetAt) ? record : { count: 0, resetAt: now + LOGIN_WINDOW_MS };
        entry.count += 1;
        loginAttempts.set(clientIp, entry);
        return res.status(401).json({ error: 'Invalid username/email or password' });
    }

    loginAttempts.delete(clientIp);

    const safe = toSafeUser(user);
    const token = 'sess_' + crypto.randomBytes(24).toString('hex');
    sessions.set(token, {
        user: safe,
        expiresAt: Date.now() + SESSION_TTL_MS
    });
    saveSessionsToDisk();

    logAudit(`${user.name} (${user.role})`, 'Session Login', 'Web Dashboard', 'Authenticated successfully');

    res.json({
        token,
        user: safe
    });
});

app.get('/api/auth/me', authMiddleware, (req, res) => {
    res.json({ user: req.user });
});

app.post('/api/duty', authMiddleware, (req, res) => {
    const live = users.find(u => u.id === req.user.id);
    if (!live) return res.status(404).json({ error: 'User not found' });
    const nextState = typeof req.body.onDuty === 'boolean' ? req.body.onDuty : !(live.onDuty !== false);
    live.onDuty = nextState;
    live.dutyUpdatedAt = new Date().toISOString();
    saveUsersToDisk();

    const safe = toSafeUser(live);
    for (const sess of sessions.values()) {
        if (sess.user && sess.user.id === live.id) sess.user = safe;
    }
    saveSessionsToDisk();

    logAudit(`${live.name} (${live.role})`, nextState ? 'Enter Duty' : 'Leave Duty', live.email, `Duty status set to ${nextState ? 'On Duty' : 'Off Duty'}`);
    for (const v of viewers) {
        if (v.readyState === WebSocket.OPEN) {
            if (v.viewerUser && v.viewerUser.id === live.id) v.viewerUser = safe;
            v.send(JSON.stringify({ type: 'duty_update', user: safe }));
        }
    }
    res.json({ success: true, user: safe });
});

app.post('/api/auth/logout', (req, res) => {
    const token = getBearerToken(req);
    if (token && sessions.has(token)) {
        const u = sessions.get(token).user;
        logAudit(`${u.name} (${u.role})`, 'Session Logout', 'Web Dashboard', 'Signed out');
        sessions.delete(token);
        saveSessionsToDisk();
    }
    res.json({ success: true });
});

// ----------------------------------------------------
// REST Endpoints: Admin Panel Only (/api/admin/*)
// ----------------------------------------------------
app.get('/api/admin/users', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const safeUsers = users.map(toSafeUser);
    res.json({ users: safeUsers });
});

app.post('/api/admin/users', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const { name, email, role, password, username } = req.body;
    if (!name || !email || !role) {
        return res.status(400).json({ error: 'Name, email, and role are required' });
    }
    const cleanEmail = email.toLowerCase().trim();
    if (users.some(u => u.email.toLowerCase() === cleanEmail || (u.username && u.username.toLowerCase() === cleanEmail))) {
        return res.status(400).json({ error: 'A user with this username or email already exists' });
    }

    const rawPass = password || crypto.randomBytes(12).toString('base64url');
    const now = new Date().toISOString();
    const newUser = {
        id: 'usr-' + crypto.randomUUID().slice(0, 8),
        username: username || name,
        name,
        email: cleanEmail,
        password: hashPassword(rawPass),
        role: role === 'admin' ? 'admin' : 'technician',
        avatar: name.split(' ').map(n => n[0]).join('').toUpperCase().slice(0, 2) || 'US',
        onDuty: typeof req.body.onDuty === 'boolean' ? req.body.onDuty : true,
        dutyUpdatedAt: now,
        createdAt: now
    };

    users.push(newUser);
    saveUsersToDisk();
    logAudit(`${req.user.name} (admin)`, 'Create User', newUser.email, `Created ${newUser.role} account`);

    const onboardingSmtp = getSmtpProfileForTask('onboarding');
    let emailStatus = 'smtp_unconfigured';
    if (onboardingSmtp && onboardingSmtp.host && newUser.email.includes('@')) {
        const proto = (req.headers['x-forwarded-proto'] === 'https' || req.secure) ? 'https' : 'http';
        const loginUrl = `${proto}://${req.headers.host || '127.0.0.1:3030'}`;
        emailStatus = 'sending';
        sendSmtpMail({
            host: onboardingSmtp.host,
            port: onboardingSmtp.port,
            secure: onboardingSmtp.secure,
            user: onboardingSmtp.user,
            pass: onboardingSmtp.pass,
            from: onboardingSmtp.from || onboardingSmtp.user,
            toList: [newUser.email],
            subject: 'Your FleetDeck Account Credentials',
            textBody: `Welcome to FleetDeck, ${newUser.name}.\n\nLogin URL: ${loginUrl}\nUsername: ${newUser.username}\nEmail: ${newUser.email}\nPassword: ${rawPass}\nRole: ${newUser.role}`,
            htmlBody: buildFleetDeckEmailHtml({
                badge: 'NEW ACCOUNT',
                badgeBg: '#EFF6FF',
                badgeFg: '#1D4ED8',
                title: `Welcome to FleetDeck, ${newUser.name}`,
                subtitle: 'Your technician account has been created.',
                rows: [
                    ['Login URL', loginUrl],
                    ['Username', newUser.username],
                    ['Email', newUser.email],
                    ['Password', rawPass],
                    ['Role', newUser.role.toUpperCase()]
                ],
                footer: 'Keep these credentials safe and sign in at your earliest convenience.'
            })
        }).catch(err => {
            console.warn('[FleetDeck SMTP] User onboarding email failed:', err.message);
        });
    }

    res.status(201).json({
        user: toSafeUser(newUser),
        emailStatus
    });
});

app.patch('/api/admin/users/:id/duty', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const target = users.find(u => u.id === req.params.id);
    if (!target) return res.status(404).json({ error: 'User not found' });
    const nextState = typeof req.body.onDuty === 'boolean' ? req.body.onDuty : !(target.onDuty !== false);
    target.onDuty = nextState;
    target.dutyUpdatedAt = new Date().toISOString();
    saveUsersToDisk();

    const safe = toSafeUser(target);
    for (const sess of sessions.values()) {
        if (sess.user && sess.user.id === target.id) sess.user = safe;
    }
    saveSessionsToDisk();

    logAudit(`${req.user.name} (admin)`, nextState ? 'Admin Set On Duty' : 'Admin Set Off Duty', target.email, safe.name);
    for (const v of viewers) {
        if (v.readyState === WebSocket.OPEN) {
            if (v.viewerUser && v.viewerUser.id === target.id) v.viewerUser = safe;
            v.send(JSON.stringify({ type: 'duty_update', user: safe }));
        }
    }
    res.json({ success: true, user: safe });
});

app.delete('/api/admin/users/:id', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const { id } = req.params;
    if (id === req.user.id) {
        return res.status(400).json({ error: 'Cannot delete your own active administrator account' });
    }
    const idx = users.findIndex(u => u.id === id);
    if (idx === -1) {
        return res.status(404).json({ error: 'User not found' });
    }
    const deleted = users.splice(idx, 1)[0];
    saveUsersToDisk();
    let sessionRevoked = false;
    for (const [tok, sess] of sessions.entries()) {
        if (sess.user && sess.user.id === id) {
            sessions.delete(tok);
            sessionRevoked = true;
        }
    }
    if (sessionRevoked) saveSessionsToDisk();
    logAudit(`${req.user.name} (admin)`, 'Delete User', deleted.email, `Removed ${deleted.role} account`);
    res.json({ success: true, deletedId: id });
});

let serverPublicIp = process.env.FLEETDECK_PUBLIC_IP || '';
async function detectPublicIp() {
    if (serverPublicIp) return;
    try {
        const res = await fetch('https://api.ipify.org');
        if (res.ok) {
            serverPublicIp = (await res.text()).trim();
            console.log(`[FleetDeck Hub] Detected Public IP: ${serverPublicIp}`);
        }
    } catch (e) {
        const lan = getServerNetworkIPs();
        serverPublicIp = lan[0] || '127.0.0.1';
        console.log(`[FleetDeck Hub] Public IP detection skipped; using ${serverPublicIp}`);
    }
}
detectPublicIp();

function getServerNetworkIPs() {
    const interfaces = os.networkInterfaces();
    const ips = [];
    for (const name of Object.keys(interfaces)) {
        for (const iface of interfaces[name]) {
            if (iface.family === 'IPv4' && !iface.internal) {
                ips.push(iface.address);
            }
        }
    }
    return ips;
}

app.get('/api/admin/tokens', authMiddleware, adminOnlyMiddleware, (req, res) => {
    res.json({ 
        tokens: agentTokens,
        lanIps: getServerNetworkIPs(),
        publicIp: serverPublicIp,
        port: PORT
    });
});

app.post('/api/admin/tokens', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const { name } = req.body;
    const newToken = {
        id: 'tok-' + crypto.randomUUID().slice(0, 8),
        name: name || 'Agent Enrollment Key',
        token: 'fldk_live_' + crypto.randomBytes(16).toString('hex'),
        createdAt: new Date().toISOString(),
        createdBy: req.user.name,
        uses: 0
    };
    agentTokens.unshift(newToken);
    saveTokensToDisk();
    logAudit(`${req.user.name} (admin)`, 'Generate Enrollment Token', newToken.name, `Issued key ${newToken.token.slice(0, 14)}...`);
    res.status(201).json({ token: newToken });
});

app.delete('/api/admin/tokens/:id', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const { id } = req.params;
    const idx = agentTokens.findIndex(t => t.id === id);
    if (idx === -1) {
        return res.status(404).json({ error: 'Token not found' });
    }
    const deleted = agentTokens.splice(idx, 1)[0];
    saveTokensToDisk();
    logAudit(`${req.user.name} (admin)`, 'Revoke Token', deleted.name, `Deleted key ${deleted.token.slice(0, 14)}...`);
    res.json({ success: true, deletedId: id });
});

function getForwardedProto(req) {
    const raw = (req.headers['x-forwarded-proto'] || '').toString().split(',')[0].trim().toLowerCase();
    const isHttps = raw === 'https' || req.protocol === 'https';
    return {
        httpProto: isHttps ? 'https' : 'http',
        wsProto: isHttps ? 'wss' : 'ws'
    };
}

// Dynamic PowerShell Installer Script Delivery
app.get('/install.ps1', (req, res) => {
    const host = sanitizeHost(req.headers.host);
    const token = sanitizeToken(req.query.token || req.query.Token || (agentTokens[0] ? agentTokens[0].token : 'fldk_live_default'));
    const { httpProto, wsProto } = getForwardedProto(req);
    const hubWsUrl = `${wsProto}://${host}`;

    const script = `# FleetDeck Agent 1-Click Bootstrap Script
$Token = "${token}"
$Hub = "${hubWsUrl}"

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "       FleetDeck Windows Agent Automated Installer      " -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "Hub Target: $Hub" -ForegroundColor Gray
Write-Host "Token: $Token" -ForegroundColor Gray

# Python Discovery Routine
function Find-PythonExe {
    $cmd = Get-Command "python.exe" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $cmd = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $knownPaths = @(
        "$env:LOCALAPPDATA\\Programs\\Python\\Python3*\\python.exe",
        "$env:ProgramFiles\\Python3*\\python.exe",
        "$env:ProgramFiles(x86)\\Python3*\\python.exe",
        "C:\\Python3*\\python.exe"
    )
    foreach ($pat in $knownPaths) {
        $found = Resolve-Path $pat -ErrorAction SilentlyContinue
        if ($found) { return $found[-1].Path }
    }
    return $null
}

$PythonExe = Find-PythonExe

# Automated Zero-Touch Python Installation if absent
if (-not $PythonExe) {
    Write-Host "[FleetDeck] Python 3 not detected on system. Initiating automated silent installation..." -ForegroundColor Yellow

    # Method 1: Windows Package Manager (winget)
    $winget = Get-Command "winget.exe" -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Host "[FleetDeck] Attempting install via Windows Package Manager (winget)..." -ForegroundColor Cyan
        try {
            & winget install Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements --scope machine | Out-Null
        } catch {}
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
        $PythonExe = Find-PythonExe
    }

    # Method 2: Direct official python.org 64-bit silent installer fallback
    if (-not $PythonExe) {
        Write-Host "[FleetDeck] Downloading official Python 3.11 64-bit installer from python.org..." -ForegroundColor Cyan
        $pyInstaller = "$env:TEMP\\python-3.11.9-amd64.exe"
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" -OutFile $pyInstaller -UseBasicParsing
            Write-Host "[FleetDeck] Executing silent Python 3.11 engine setup (please wait ~20-30s)..." -ForegroundColor Cyan
            $instProc = Start-Process -FilePath $pyInstaller -ArgumentList "/quiet", "InstallAllUsers=1", "PrependPath=1", "Include_pip=1", "Include_test=0" -Wait -PassThru
            Remove-Item $pyInstaller -Force -ErrorAction SilentlyContinue
        } catch {
            Write-Host "[ERROR] Could not download Python: $_" -ForegroundColor Red
        }

        $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
        $PythonExe = Find-PythonExe
    }
}

if (-not $PythonExe) {
    Write-Host "[ERROR] Automatic Python installation failed. Please install Python 3.10+ from python.org." -ForegroundColor Red
    return
}

Write-Host "[OK] Python runtime active: $PythonExe" -ForegroundColor Green

# 1. Terminate any previously running FleetDeck service/agent instances to release file locks
Write-Host "Stopping any existing FleetDeck background services & processes..." -ForegroundColor Gray
try {
    & sc.exe stop FleetDeckElevation 2>$null | Out-Null
    Start-Sleep -Milliseconds 400
    Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%agent.py%'" -ErrorAction SilentlyContinue | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
} catch {}
Start-Sleep -Milliseconds 600

$InstallDir = "$env:ProgramData\\FleetDeck"
if (-not (Test-Path $InstallDir)) {
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
}

$AgentPath = "$InstallDir\\agent.py"
$AgentUrl = "${httpProto}://${host}/agent.py?ts=" + [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()

Write-Host "Downloading latest agent payload (v${CURRENT_AGENT_VERSION}) from $AgentUrl..." -ForegroundColor Yellow
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $wc = New-Object System.Net.WebClient
    $wc.Headers.Add("Cache-Control", "no-cache")
    $wc.Headers.Add("Pragma", "no-cache")
    $wc.DownloadFile($AgentUrl, $AgentPath)
    Write-Host "[OK] Agent staged at $AgentPath" -ForegroundColor Green
} catch {
    Invoke-WebRequest -Uri $AgentUrl -OutFile $AgentPath -UseBasicParsing -Headers @{"Cache-Control"="no-cache"}
    Write-Host "[OK] Agent staged at $AgentPath" -ForegroundColor Green
}

Write-Host "Checking / installing dependencies (mss, opencv, psutil, websockets, soundcard)..." -ForegroundColor Yellow
& $PythonExe -m pip install --quiet mss opencv-python psutil websockets numpy soundcard cffi

Write-Host "Configuring autostart & UAC/Lock-Screen elevation service..." -ForegroundColor Cyan

# Purge any legacy Session 0 NSSM service
$NssmExe = "$InstallDir\\nssm.exe"
try {
    if (Test-Path $NssmExe) {
        & $NssmExe stop FleetDeckAgent 2>$null | Out-Null
        & $NssmExe remove FleetDeckAgent confirm 2>$null | Out-Null
    }
} catch {}

$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$ServiceInstalled = $false
$ArgStr = '\"' + $AgentPath + '\" --hub \"' + $Hub + '\" --token \"' + $Token + '\"'

if ($IsAdmin) {
    try {
        # Enable Software SAS so SendSAS works for Ctrl+Alt+Del over LocalSystem service
        & reg.exe add "HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System" /v SoftwareSASGeneration /t REG_DWORD /d 3 /f 2>$null | Out-Null

        # Clean legacy task/run entries so LocalSystem service is sole session orchestrator
        Unregister-ScheduledTask -TaskName "FleetDeckAgent" -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
        Remove-ItemProperty -Path "HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" -Name "FleetDeckAgent" -ErrorAction SilentlyContinue | Out-Null
        Remove-ItemProperty -Path "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" -Name "FleetDeckAgent" -ErrorAction SilentlyContinue | Out-Null

        & sc.exe delete FleetDeckElevation 2>$null | Out-Null
        Start-Sleep -Milliseconds 400
        $ServiceBin = '\"' + $PythonExe + '\" \"' + $AgentPath + '\" --service --hub \"' + $Hub + '\" --token \"' + $Token + '\"'
        & sc.exe create FleetDeckElevation binPath= $ServiceBin start= auto obj= LocalSystem DisplayName= "FleetDeck UAC & Secure Desktop Service" | Out-Null
        & sc.exe failure FleetDeckElevation reset= 86400 actions= restart/3000/restart/5000/restart/10000 2>$null | Out-Null
        & sc.exe start FleetDeckElevation | Out-Null
        Start-Sleep -Seconds 2
        $SvcState = (& sc.exe query FleetDeckElevation | Out-String)
        if ($SvcState -match "RUNNING") {
            $ServiceInstalled = $true
            Write-Host "[SUCCESS] FleetDeckElevation LocalSystem service running (UAC + Lock Screen + Ctrl+Alt+Del enabled)!" -ForegroundColor Green
        }
    } catch {
        Write-Host "[NOTE] Elevated service registration note: $_" -ForegroundColor Yellow
    }
}

if (-not $ServiceInstalled) {
    # User-mode fallback persistence (Scheduled Task, Run Key & Startup Shortcut)
    try {
        $TaskName = "FleetDeckAgent"
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
        $TaskAction = New-ScheduledTaskAction -Execute $PythonExe -Argument $ArgStr
        $TrigLogon = New-ScheduledTaskTrigger -AtLogOn
        $TaskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName $TaskName -Action $TaskAction -Trigger $TrigLogon -Settings $TaskSettings -RunLevel Highest -Force | Out-Null
        Write-Host "[OK] Windows Scheduled Task '$TaskName' registered (interactive user session)." -ForegroundColor Green
    } catch {
        Write-Host "[NOTE] Task Scheduler note: $_" -ForegroundColor Yellow
    }

    $RunCmd = '\"' + $PythonExe + '\" \"' + $AgentPath + '\" --hub \"' + $Hub + '\" --token \"' + $Token + '\"'
    try {
        Set-ItemProperty -Path "HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" -Name "FleetDeckAgent" -Value $RunCmd -ErrorAction Stop
        Write-Host "[OK] Registered HKLM Run entry for system boot." -ForegroundColor Green
    } catch {
        try {
            Set-ItemProperty -Path "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" -Name "FleetDeckAgent" -Value $RunCmd -ErrorAction SilentlyContinue
            Write-Host "[OK] Registered HKCU Run entry for system boot." -ForegroundColor Green
        } catch {}
    }

    try {
        $WshShell = New-Object -ComObject WScript.Shell
        $StartupDir = "$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"
        if (-not (Test-Path $StartupDir)) {
            $StartupDir = "$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"
        }
        if (Test-Path $StartupDir) {
            $Shortcut = $WshShell.CreateShortcut("$StartupDir\\FleetDeckAgent.lnk")
            $Shortcut.TargetPath = $PythonExe
            $Shortcut.Arguments = $ArgStr
            $Shortcut.WindowStyle = 7
            $Shortcut.Save()
            Write-Host "[OK] Staged Startup Folder shortcut." -ForegroundColor Green
        }
    } catch {}

    try {
        Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%agent.py%'" -ErrorAction SilentlyContinue | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        }
    } catch {}

    Write-Host "Starting FleetDeck agent in background..." -ForegroundColor Green
    $ProcessArgs = @("$AgentPath", "--hub", "$Hub", "--token", "$Token")
    $Proc = Start-Process -FilePath $PythonExe -ArgumentList $ProcessArgs -RedirectStandardOutput "$InstallDir\\agent.log" -RedirectStandardError "$InstallDir\\agent_error.log" -PassThru -WindowStyle Hidden
    Start-Sleep -Seconds 2

    if ($Proc.HasExited) {
        Write-Host "[ERROR] FleetDeck agent exited unexpectedly!" -ForegroundColor Red
        if (Test-Path "$InstallDir\\agent_error.log") {
            Write-Host "--- Error Log ---" -ForegroundColor Yellow
            Get-Content "$InstallDir\\agent_error.log" | Write-Host -ForegroundColor Yellow
        }
    } else {
        Write-Host "[SUCCESS] FleetDeck Agent running in User Mode (PID: $($Proc.Id)). Run elevated for UAC/Lock-Screen access." -ForegroundColor Green
    }
}
`;
    res.type('text/plain').send(script);
});

// Provide agent.py direct download for install script
app.get('/agent.py', (req, res) => {
    const agentFilePath = path.join(__dirname, '..', 'agent', 'agent.py');
    res.sendFile(agentFilePath);
});

app.get('/api/admin/audit', authMiddleware, adminOnlyMiddleware, (req, res) => {
    res.json({ logs: auditLogs });
});

// ----------------------------------------------------
// Enrolled Devices Fleet Registry & Persistence
// ----------------------------------------------------
const CURRENT_AGENT_VERSION = "2.10.5";
const DEMO_DEVICE_ID = 'demo-workstation-01';
const devicesFilePath = path.join(__dirname, 'devices.json');
const deviceMetaFilePath = path.join(__dirname, 'device_meta.json');
const ticketsFilePath = path.join(__dirname, 'tickets.json');
const scriptsFilePath = path.join(__dirname, 'scripts.json');
const scriptRunsFilePath = path.join(__dirname, 'script_runs.json');
const alertsConfigFilePath = path.join(__dirname, 'alerts_config.json');
const alertsLogFilePath = path.join(__dirname, 'alerts_log.json');
const devicesRegistry = new Map(); // id -> info
const deviceMetaMap = new Map();   // id -> { alias, tags, notes, updatedAt, updatedBy }
const supportChatHistory = new Map(); // id -> Array<{ id, sender, author, text, timestamp }>
let ticketsStore = [];
let scriptsStore = [];
let scriptRunsStore = [];
const pendingScriptTimeouts = new Map(); // `${runId}::${deviceId}` -> timeoutId
const agentSockets = new Map();    // id -> ws
const viewers = new Set();         // Set of viewer ws

const ALLOWED_TICKET_STATUS = new Set(['open', 'in_progress', 'resolved']);
const ALLOWED_TICKET_PRIORITY = new Set(['low', 'normal', 'high', 'urgent']);

function loadTicketsFromDisk() {
    try {
        if (fs.existsSync(ticketsFilePath)) {
            const raw = fs.readFileSync(ticketsFilePath, 'utf8');
            const list = JSON.parse(raw);
            if (Array.isArray(list)) ticketsStore = list;
            console.log(`[FleetDeck Hub] Loaded ${ticketsStore.length} help desk ticket(s) from tickets.json`);
        }
    } catch (e) {
        console.error('Failed to load tickets from disk:', e);
    }
}
loadTicketsFromDisk();

function saveTicketsToDisk() {
    try {
        fs.writeFileSync(ticketsFilePath, JSON.stringify(ticketsStore, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save tickets to disk:', e);
    }
}

function broadcastTicketEvent(type, payloadObj) {
    const msg = JSON.stringify({ type, ...payloadObj });
    for (const v of viewers) {
        if (v.readyState === WebSocket.OPEN) v.send(msg);
    }
}

function broadcastOnDutyEvent(type, payloadObj) {
    const msg = JSON.stringify({ type, ...payloadObj });
    for (const v of viewers) {
        if (v.readyState === WebSocket.OPEN && v.viewerUser && isUserOnDuty(v.viewerUser.id)) {
            v.send(msg);
        }
    }
}

// ----------------------------------------------------
// Duty-Gated Health Alerts (Disk, CPU, RAM) & SMTP Mailer
// ----------------------------------------------------
let alertsConfig = {
    enabled: true,
    cpuThreshold: 90,
    ramThreshold: 90,
    diskThreshold: 90,
    sustainedSamples: 3,
    cooldownMinutes: 15,
    notifyTicketsByEmail: true,
    smtp: {
        host: process.env.FLEETDECK_SMTP_HOST || '',
        port: Number(process.env.FLEETDECK_SMTP_PORT || 587) || 587,
        secure: process.env.FLEETDECK_SMTP_SECURE === 'true',
        user: process.env.FLEETDECK_SMTP_USER || '',
        pass: process.env.FLEETDECK_SMTP_PASS || '',
        from: process.env.FLEETDECK_SMTP_FROM || ''
    },
    smtpProfiles: [],
    smtpRoutes: {
        onboarding: '',
        alerts: '',
        tickets: ''
    }
};
let alertsLog = [];
const deviceAlertState = new Map(); // deviceId -> { cpuStreak, ramStreak, lastTriggered: { cpu, ram, disk } }

function getSmtpProfileForTask(taskKey) {
    const profiles = Array.isArray(alertsConfig.smtpProfiles) ? alertsConfig.smtpProfiles : [];
    const byPurpose = profiles.find(p => p.host && Array.isArray(p.purposes) && p.purposes.includes(taskKey));
    if (byPurpose) return byPurpose;
    const routeId = alertsConfig.smtpRoutes && alertsConfig.smtpRoutes[taskKey];
    if (routeId) {
        const hit = profiles.find(p => p.id === routeId);
        if (hit && hit.host) return hit;
    }
    if (profiles.length > 0 && profiles[0].host) return profiles[0];
    if (alertsConfig.smtp && alertsConfig.smtp.host) return alertsConfig.smtp;
    return null;
}

function saveAlertsConfigToDisk() {
    try {
        fs.writeFileSync(alertsConfigFilePath, JSON.stringify(alertsConfig, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save alerts config:', e);
    }
}

function saveAlertsLogToDisk() {
    try {
        fs.writeFileSync(alertsLogFilePath, JSON.stringify(alertsLog, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save alerts log:', e);
    }
}

function loadAlertsFromDisk() {
    try {
        if (fs.existsSync(alertsConfigFilePath)) {
            const parsed = JSON.parse(fs.readFileSync(alertsConfigFilePath, 'utf8'));
            if (parsed && typeof parsed === 'object') {
                alertsConfig = {
                    ...alertsConfig,
                    ...parsed,
                    smtp: { ...alertsConfig.smtp, ...(parsed.smtp || {}) },
                    smtpProfiles: Array.isArray(parsed.smtpProfiles) ? parsed.smtpProfiles : [],
                    smtpRoutes: { ...alertsConfig.smtpRoutes, ...(parsed.smtpRoutes || {}) }
                };
            }
        }
        if (alertsConfig.smtpProfiles.length === 0 && alertsConfig.smtp && alertsConfig.smtp.host) {
            const defId = 'SMTP-DEFAULT';
            alertsConfig.smtpProfiles.push({
                id: defId,
                name: 'Default SMTP',
                host: alertsConfig.smtp.host,
                port: alertsConfig.smtp.port || 587,
                secure: Boolean(alertsConfig.smtp.secure),
                user: alertsConfig.smtp.user || '',
                pass: alertsConfig.smtp.pass || '',
                from: alertsConfig.smtp.from || '',
                purposes: ['onboarding', 'alerts', 'tickets']
            });
            alertsConfig.smtpRoutes = {
                onboarding: alertsConfig.smtpRoutes.onboarding || defId,
                alerts: alertsConfig.smtpRoutes.alerts || defId,
                tickets: alertsConfig.smtpRoutes.tickets || defId
            };
            saveAlertsConfigToDisk();
        }
        if (fs.existsSync(alertsLogFilePath)) {
            const list = JSON.parse(fs.readFileSync(alertsLogFilePath, 'utf8'));
            if (Array.isArray(list)) alertsLog = list.slice(0, 100);
        }
    } catch (e) {
        console.error('Failed to load alerts state:', e);
    }
}
loadAlertsFromDisk();

function sanitizeHeaderVal(str) {
    return String(str || '').replace(/[\r\n]+/g, ' ').trim();
}

function readSmtpResponse(socket, timeoutMs = 8000) {
    return new Promise((resolve, reject) => {
        let buf = '';
        const timer = setTimeout(() => {
            cleanup();
            reject(new Error('SMTP timeout waiting for server response'));
        }, timeoutMs);

        function onData(chunk) {
            buf += chunk.toString('utf8');
            const lines = buf.split(/\r?\n/);
            // Complete multiline SMTP response ends with "XYZ ..." (space after 3-digit code)
            for (let i = lines.length - 1; i >= 0; i--) {
                if (/^\d{3} /.test(lines[i])) {
                    cleanup();
                    resolve({ code: Number(lines[i].slice(0, 3)), text: buf.trim() });
                    return;
                }
            }
        }
        function onErr(err) { cleanup(); reject(err); }
        function onClose() { cleanup(); reject(new Error('SMTP connection closed unexpectedly')); }
        function cleanup() {
            clearTimeout(timer);
            socket.off('data', onData);
            socket.off('error', onErr);
            socket.off('close', onClose);
        }
        socket.on('data', onData);
        socket.on('error', onErr);
        socket.on('close', onClose);
    });
}

async function sendSmtpCommand(socket, cmd, expectedCodes) {
    const p = readSmtpResponse(socket);
    socket.write(cmd + '\r\n');
    const resp = await p;
    if (expectedCodes && !expectedCodes.includes(resp.code)) {
        throw new Error(`SMTP rejected command (${resp.code}): ${resp.text}`);
    }
    return resp;
}

async function sendSmtpMail({ host, port, secure, user, pass, from, toList, subject, textBody, htmlBody }) {
    const cleanHost = sanitizeHeaderVal(host);
    const cleanPort = Number(port) || (secure ? 465 : 587);
    const cleanTo = (Array.isArray(toList) ? toList : [toList]).map(sanitizeHeaderVal).filter(Boolean);
    const cleanFrom = sanitizeHeaderVal(from || user || 'fleetdeck@localhost');
    if (!cleanHost) throw new Error('SMTP host is not configured');
    if (cleanTo.length === 0) throw new Error('No on-duty email recipients');

    const opts = { host: cleanHost, port: cleanPort, timeout: 8000 };
    let sock = secure
        ? tls.connect({ ...opts, rejectUnauthorized: process.env.FLEETDECK_SMTP_REJECT_UNAUTH !== 'false' })
        : net.connect(opts);
    sock.setTimeout(8000);
    const greetPromise = readSmtpResponse(sock);
    sock.once('timeout', () => { try { sock.destroy(new Error('SMTP TCP connect timeout')); } catch {} });

    try {
        const greet = await greetPromise;
        if (greet.code !== 220) throw new Error(`Unexpected SMTP banner (${greet.code}): ${greet.text}`);
        let ehlo = await sendSmtpCommand(sock, 'EHLO fleetdeck.local', [250]);

        if (!secure && /STARTTLS/i.test(ehlo.text)) {
            await sendSmtpCommand(sock, 'STARTTLS', [220]);
            sock = await new Promise((resolve, reject) => {
                const upgraded = tls.connect({
                    socket: sock,
                    servername: cleanHost,
                    rejectUnauthorized: process.env.FLEETDECK_SMTP_REJECT_UNAUTH !== 'false'
                }, () => resolve(upgraded));
                upgraded.once('error', reject);
            });
            await sendSmtpCommand(sock, 'EHLO fleetdeck.local', [250]);
        }

        if (user && pass) {
            await sendSmtpCommand(sock, 'AUTH LOGIN', [334]);
            await sendSmtpCommand(sock, Buffer.from(String(user), 'utf8').toString('base64'), [334]);
            await sendSmtpCommand(sock, Buffer.from(String(pass), 'utf8').toString('base64'), [235]);
        }

        await sendSmtpCommand(sock, `MAIL FROM:<${cleanFrom}>`, [250]);
        for (const rcpt of cleanTo) {
            await sendSmtpCommand(sock, `RCPT TO:<${rcpt}>`, [250, 251]);
        }
        await sendSmtpCommand(sock, 'DATA', [354]);

        const safeSubject = sanitizeHeaderVal(subject);
        const plainBody = String(textBody || '').replace(/\r?\n/g, '\r\n').replace(/^\./gm, '..');
        let mime;
        if (htmlBody) {
            const boundary = 'fd_' + crypto.randomBytes(12).toString('hex');
            const safeHtml = String(htmlBody).replace(/\r?\n/g, '\r\n').replace(/^\./gm, '..');
            mime = [
                `From: FleetDeck <${cleanFrom}>`,
                `To: ${cleanTo.join(', ')}`,
                `Subject: ${safeSubject}`,
                `Date: ${new Date().toUTCString()}`,
                'MIME-Version: 1.0',
                `Content-Type: multipart/alternative; boundary="${boundary}"`,
                '',
                `--${boundary}`,
                'Content-Type: text/plain; charset=UTF-8',
                '',
                plainBody,
                '',
                `--${boundary}`,
                'Content-Type: text/html; charset=UTF-8',
                '',
                safeHtml,
                '',
                `--${boundary}--`,
                '.'
            ].join('\r\n');
        } else {
            mime = [
                `From: FleetDeck <${cleanFrom}>`,
                `To: ${cleanTo.join(', ')}`,
                `Subject: ${safeSubject}`,
                `Date: ${new Date().toUTCString()}`,
                'MIME-Version: 1.0',
                'Content-Type: text/plain; charset=UTF-8',
                '',
                plainBody,
                '.'
            ].join('\r\n');
        }
        await sendSmtpCommand(sock, mime, [250]);
        try { await sendSmtpCommand(sock, 'QUIT', [221]); } catch {}
    } finally {
        try { sock.destroy(); } catch {}
    }
}

function escapeEmailHtml(val) {
    return String(val ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function buildFleetDeckEmailHtml({ badge, badgeBg, badgeFg, title, subtitle, rows, messageBox, footer }) {
    const rowsHtml = (rows || []).map(([k, v]) => `
        <tr>
            <td style="padding:7px 10px; font-size:12px; color:#64748B; font-weight:600; border-bottom:1px solid #F1F5F9; width:130px;">${escapeEmailHtml(k)}</td>
            <td style="padding:7px 10px; font-size:12.5px; color:#0F172A; font-weight:600; border-bottom:1px solid #F1F5F9;">${escapeEmailHtml(v)}</td>
        </tr>
    `).join('');

    const msgHtml = messageBox ? `
        <div style="margin-top:14px; padding:12px 14px; background:#F8FAFC; border:1px solid #E2E8F0; border-radius:8px; font-size:13px; color:#0F172A; line-height:1.5; white-space:pre-wrap;">${escapeEmailHtml(messageBox)}</div>
    ` : '';

    return `<!DOCTYPE html>
<html>
<body style="margin:0; padding:24px 12px; background:#F8FAFC; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px; margin:0 auto; background:#FFFFFF; border:1px solid #E2E8F0; border-radius:12px; overflow:hidden;">
    <tr>
      <td style="padding:18px 22px; border-bottom:1px solid #E2E8F0; background:#FFFFFF;">
        <span style="display:inline-block; background:#2563EB; color:#FFFFFF; font-weight:700; font-size:11px; padding:4px 8px; border-radius:6px; letter-spacing:0.4px; vertical-align:middle;">FD</span>
        <span style="font-size:15px; font-weight:700; color:#0F172A; margin-left:8px; vertical-align:middle;">FleetDeck</span>
        <span style="float:right; display:inline-block; background:${badgeBg || '#EFF6FF'}; color:${badgeFg || '#1D4ED8'}; font-size:11px; font-weight:700; padding:3px 9px; border-radius:999px;">${escapeEmailHtml(badge || 'ALERT')}</span>
      </td>
    </tr>
    <tr>
      <td style="padding:20px 22px;">
        <div style="font-size:17px; font-weight:700; color:#0F172A;">${escapeEmailHtml(title)}</div>
        ${subtitle ? `<div style="font-size:13px; color:#64748B; margin-top:4px;">${escapeEmailHtml(subtitle)}</div>` : ''}
        ${rowsHtml ? `<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:14px; border:1px solid #E2E8F0; border-radius:8px; border-collapse:collapse;">${rowsHtml}</table>` : ''}
        ${msgHtml}
      </td>
    </tr>
    <tr>
      <td style="padding:12px 22px; background:#F8FAFC; border-top:1px solid #E2E8F0; font-size:11.5px; color:#64748B;">
        ${escapeEmailHtml(footer || 'Sent to On-Duty FleetDeck technicians.')}
      </td>
    </tr>
  </table>
</body>
</html>`;
}

function recordAndDispatchHealthAlert({ metric, value, threshold, dev, message }) {
    const recipients = getOnDutyEmailRecipients();
    const smtpProf = getSmtpProfileForTask('alerts');
    const alert = {
        id: 'ALT-' + crypto.randomUUID().slice(0, 6).toUpperCase(),
        metric,
        value,
        threshold,
        deviceId: dev.id,
        hostname: dev.hostname,
        alias: dev.alias || '',
        message,
        emailedTo: [],
        emailStatus: recipients.length === 0 ? 'no_tech_on_duty' : (smtpProf && smtpProf.host ? 'sending' : 'smtp_unconfigured'),
        createdAt: new Date().toISOString()
    };
    alertsLog.unshift(alert);
    if (alertsLog.length > 100) alertsLog.pop();
    saveAlertsLogToDisk();

    logAudit('System Monitor', `Alert: ${metric.toUpperCase()}`, dev.alias || dev.hostname, message);
    broadcastOnDutyEvent('health_alert', { alert });

    if (smtpProf && smtpProf.host && recipients.length > 0) {
        sendSmtpMail({
            host: smtpProf.host,
            port: smtpProf.port,
            secure: smtpProf.secure,
            user: smtpProf.user,
            pass: smtpProf.pass,
            from: smtpProf.from || smtpProf.user,
            toList: recipients,
            subject: `[FleetDeck Alert] ${metric.toUpperCase()} on ${dev.alias || dev.hostname}`,
            textBody: `${message}\n\nDevice: ${dev.alias ? `${dev.alias} (${dev.hostname})` : dev.hostname}\nIP: ${dev.ip}\nOS: ${dev.os}\nTime: ${alert.createdAt}`,
            htmlBody: buildFleetDeckEmailHtml({
                badge: `${metric.toUpperCase()} ALERT`,
                badgeBg: '#FFE4E6',
                badgeFg: '#BE123C',
                title: `${metric.toUpperCase()} Threshold Exceeded`,
                subtitle: dev.alias ? `${dev.alias} (${dev.hostname})` : dev.hostname,
                rows: [
                    ['Device', dev.alias ? `${dev.alias} (${dev.hostname})` : dev.hostname],
                    ['IP Address', dev.ip],
                    ['OS', dev.os],
                    ['Current Value', `${Number(value).toFixed(0)}% (Threshold: ${threshold}%)`],
                    ['Triggered At', alert.createdAt]
                ],
                messageBox: message,
                footer: 'FleetDeck Telemetry Monitor • Sent only to On-Duty technicians.'
            })
        }).then(() => {
            alert.emailedTo = recipients;
            alert.emailStatus = 'sent';
            saveAlertsLogToDisk();
        }).catch(err => {
            alert.emailStatus = `failed: ${err.message}`;
            saveAlertsLogToDisk();
        });
    }
    return alert;
}

function evaluateDeviceTelemetryAlerts(dev, telemetry) {
    if (!alertsConfig.enabled || !dev) return;
    let st = deviceAlertState.get(dev.id);
    if (!st) {
        st = { cpuStreak: 0, ramStreak: 0, lastTriggered: { cpu: 0, ram: 0, disk: 0 } };
        deviceAlertState.set(dev.id, st);
    }

    const now = Date.now();
    const cooldownMs = Math.max(1, Number(alertsConfig.cooldownMinutes || 15)) * 60 * 1000;
    const reqSamples = Math.max(1, Number(alertsConfig.sustainedSamples || 3));
    const cpuVal = Number(telemetry.cpu);
    const ramVal = Number(telemetry.ram);
    const diskVal = telemetry.disk !== undefined ? Number(telemetry.disk) : null;

    if (Number.isFinite(cpuVal) && cpuVal >= Number(alertsConfig.cpuThreshold || 90)) {
        st.cpuStreak += 1;
        if (st.cpuStreak >= reqSamples && (now - st.lastTriggered.cpu) >= cooldownMs) {
            st.lastTriggered.cpu = now;
            recordAndDispatchHealthAlert({
                metric: 'cpu',
                value: cpuVal,
                threshold: Number(alertsConfig.cpuThreshold),
                dev,
                message: `High CPU usage at ${cpuVal.toFixed(0)}% (threshold ${alertsConfig.cpuThreshold}%)`
            });
        }
    } else {
        st.cpuStreak = 0;
    }

    if (Number.isFinite(ramVal) && ramVal >= Number(alertsConfig.ramThreshold || 90)) {
        st.ramStreak += 1;
        if (st.ramStreak >= reqSamples && (now - st.lastTriggered.ram) >= cooldownMs) {
            st.lastTriggered.ram = now;
            recordAndDispatchHealthAlert({
                metric: 'ram',
                value: ramVal,
                threshold: Number(alertsConfig.ramThreshold),
                dev,
                message: `High memory usage at ${ramVal.toFixed(0)}% (threshold ${alertsConfig.ramThreshold}%)`
            });
        }
    } else {
        st.ramStreak = 0;
    }

    if (diskVal !== null && Number.isFinite(diskVal) && diskVal >= Number(alertsConfig.diskThreshold || 90)) {
        if ((now - st.lastTriggered.disk) >= cooldownMs) {
            st.lastTriggered.disk = now;
            const freeTxt = telemetry.diskFreeGb !== undefined ? ` (${telemetry.diskFreeGb} GB free)` : '';
            recordAndDispatchHealthAlert({
                metric: 'disk',
                value: diskVal,
                threshold: Number(alertsConfig.diskThreshold),
                dev,
                message: `Low disk space: drive ${diskVal.toFixed(0)}% used${freeTxt} (threshold ${alertsConfig.diskThreshold}%)`
            });
        }
    }
}

function notifyOnDutyForTicket(ticket) {
    const smtpProf = getSmtpProfileForTask('tickets');
    if (!alertsConfig.enabled || !alertsConfig.notifyTicketsByEmail || !smtpProf || !smtpProf.host) return;
    const recipients = getOnDutyEmailRecipients();
    if (recipients.length === 0) return;
    const firstMsg = (ticket.messages && ticket.messages[0]) ? ticket.messages[0].text : ticket.subject;
    sendSmtpMail({
        host: smtpProf.host,
        port: smtpProf.port,
        secure: smtpProf.secure,
        user: smtpProf.user,
        pass: smtpProf.pass,
        from: smtpProf.from || smtpProf.user,
        toList: recipients,
        subject: `[FleetDeck Ticket ${ticket.id}] ${ticket.subject} (${ticket.priority.toUpperCase()})`,
        textBody: `New Help Desk ticket submitted by ${ticket.requester} (${ticket.windowsUser})\n\nPC: ${ticket.alias ? `${ticket.alias} (${ticket.hostname})` : ticket.hostname}\nIP: ${ticket.ip}\nOS: ${ticket.os}\nCPU/RAM: ${ticket.metrics.cpu}% / ${ticket.metrics.ram}%\nPriority: ${ticket.priority}\n\nMessage:\n${firstMsg}`,
        htmlBody: buildFleetDeckEmailHtml({
            badge: `${ticket.priority.toUpperCase()} • ${ticket.id}`,
            badgeBg: ticket.priority === 'urgent' ? '#FFE4E6' : (ticket.priority === 'high' ? '#FFEDD5' : '#EFF6FF'),
            badgeFg: ticket.priority === 'urgent' ? '#BE123C' : (ticket.priority === 'high' ? '#C2410C' : '#1D4ED8'),
            title: ticket.subject,
            subtitle: `Submitted by ${ticket.requester} (${ticket.windowsUser})`,
            rows: [
                ['Ticket ID', ticket.id],
                ['PC', ticket.alias ? `${ticket.alias} (${ticket.hostname})` : ticket.hostname],
                ['IP Address', ticket.ip],
                ['OS', ticket.os],
                ['CPU / RAM', `${ticket.metrics.cpu}% / ${ticket.metrics.ram}%`]
            ],
            messageBox: firstMsg,
            footer: 'FleetDeck Help Desk • Reply from /tickets to pop a notification on the user screen.'
        })
    }).catch(err => {
        console.warn('[FleetDeck SMTP] Ticket email failed:', err.message);
    });
}

const DEFAULT_SCRIPTS = [
    {
        id: 'SCR-DNSFLUSH',
        name: 'Flush DNS & Renew IP',
        category: 'Networking',
        description: 'Clears the local DNS resolver cache and re-registers DNS names.',
        command: 'ipconfig /flushdns\nipconfig /registerdns',
        timeoutSec: 30
    },
    {
        id: 'SCR-UPTIME',
        name: 'Uptime & Pending Reboot',
        category: 'Diagnostics',
        description: 'Reports last boot timestamp, total uptime, and Windows Update reboot status.',
        command: '$boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime\n$up = (Get-Date) - $boot\n"Uptime: $([int]$up.TotalDays)d $($up.Hours)h $($up.Minutes)m (Last Boot: $boot)"\n$pending = Test-Path "HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\WindowsUpdate\\Auto Update\\RebootRequired"\n"Reboot Pending: $pending"',
        timeoutSec: 20
    },
    {
        id: 'SCR-SPOOLER',
        name: 'Restart Print Spooler',
        category: 'Printers',
        description: 'Restarts the Windows Spooler service cleanly and verifies Running state.',
        command: 'Restart-Service -Name Spooler -Force\nGet-Service -Name Spooler | Format-Table Name, Status, StartType -AutoSize',
        timeoutSec: 30
    },
    {
        id: 'SCR-DISKMEM',
        name: 'Disk Space & Top RAM',
        category: 'System & Cleanup',
        description: 'Shows filesystem free space in GB alongside the top 8 memory consumers.',
        command: "Get-PSDrive -PSProvider FileSystem | Select-Object Name, @{N='UsedGB';E={[math]::Round($_.Used/1GB,1)}}, @{N='FreeGB';E={[math]::Round($_.Free/1GB,1)}} | Format-Table -AutoSize\nGet-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 8 Name, Id, @{N='MB';E={[math]::Round($_.WorkingSet64/1MB,1)}} | Format-Table -AutoSize",
        timeoutSec: 25
    }
];

function saveScriptsToDisk() {
    try {
        fs.writeFileSync(scriptsFilePath, JSON.stringify(scriptsStore, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save scripts to disk:', e);
    }
}

function saveScriptRunsToDisk() {
    try {
        fs.writeFileSync(scriptRunsFilePath, JSON.stringify(scriptRunsStore, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save script runs to disk:', e);
    }
}

function loadScriptsFromDisk() {
    try {
        if (fs.existsSync(scriptsFilePath)) {
            const raw = fs.readFileSync(scriptsFilePath, 'utf8');
            const list = JSON.parse(raw);
            if (Array.isArray(list)) {
                let updatedCats = false;
                scriptsStore = list.map(s => {
                    if (!s.category) {
                        const def = DEFAULT_SCRIPTS.find(d => d.id === s.id);
                        s.category = (def && def.category) || 'General';
                        updatedCats = true;
                    }
                    return s;
                });
                if (updatedCats) saveScriptsToDisk();
            }
        } else {
            const now = new Date().toISOString();
            scriptsStore = DEFAULT_SCRIPTS.map(s => ({ ...s, createdAt: now, updatedAt: now, createdBy: 'system' }));
            saveScriptsToDisk();
        }
        if (fs.existsSync(scriptRunsFilePath)) {
            const rawRuns = fs.readFileSync(scriptRunsFilePath, 'utf8');
            const runList = JSON.parse(rawRuns);
            if (Array.isArray(runList)) {
                let fixedAny = false;
                scriptRunsStore = runList.slice(0, 40).map(run => {
                    if (run && run.status === 'running' && run.results) {
                        fixedAny = true;
                        for (const key of Object.keys(run.results)) {
                            if (run.results[key].status === 'pending') {
                                run.results[key].status = 'error';
                                run.results[key].exitCode = 1;
                                run.results[key].output = '[Interrupted by hub restart]';
                                run.results[key].finishedAt = new Date().toISOString();
                            }
                        }
                        run.status = 'completed';
                    }
                    return run;
                });
                if (fixedAny) saveScriptRunsToDisk();
            }
        }
        console.log(`[FleetDeck Hub] Loaded ${scriptsStore.length} script(s) and ${scriptRunsStore.length} run history record(s)`);
    } catch (e) {
        console.error('Failed to load scripts from disk:', e);
    }
}
loadScriptsFromDisk();

function completeScriptTarget(runId, deviceId, resultObj) {
    const run = scriptRunsStore.find(r => r.id === runId);
    if (!run || !run.results || !run.results[deviceId]) return;
    const jobKey = `${runId}::${deviceId}`;
    const timer = pendingScriptTimeouts.get(jobKey);
    if (timer) {
        clearTimeout(timer);
        pendingScriptTimeouts.delete(jobKey);
    }

    const entry = run.results[deviceId];
    if (entry.status !== 'pending') return;

    entry.status = resultObj.status || 'error';
    entry.exitCode = Number(resultObj.exitCode ?? (entry.status === 'success' ? 0 : 1));
    entry.output = String(resultObj.output || '').slice(0, 60000);
    entry.durationMs = Number(resultObj.durationMs || 0);
    entry.finishedAt = new Date().toISOString();

    const allDone = Object.values(run.results).every(r => r.status !== 'pending');
    if (allDone) {
        run.status = 'completed';
        run.finishedAt = new Date().toISOString();
    }
    saveScriptRunsToDisk();
    broadcastTicketEvent('script_run_update', { run });
}

function buildDemoScriptOutput(command) {
    const lower = String(command || '').toLowerCase();
    if (lower.includes('flushdns')) {
        return 'Windows IP Configuration\n\nSuccessfully flushed the DNS Resolver Cache.\nRegistration of DNS resource records for all adapters has been initiated.';
    }
    if (lower.includes('lastbootuptime') || lower.includes('uptime')) {
        return 'Uptime: 6d 4h 18m (Last Boot: 11/25/2026 09:42:11)\nReboot Pending: False';
    }
    if (lower.includes('spooler')) {
        return 'Name     Status  StartType\n----     ------  ---------\nSpooler Running  Automatic';
    }
    if (lower.includes('get-psdrive') || lower.includes('get-process')) {
        return 'Name UsedGB FreeGB\n---- ------ ------\nC     142.6  334.4\n\nName        Id    MB\n----        --    --\nchrome    6412 418.2\nexplorer  3290 146.8\npython    4812 112.4\ndwm       1148  84.1';
    }
    return `[DEMO-WORKSTATION-01] Executed script cleanly:\n${String(command).trim().split('\n')[0]}`;
}

function pickFreeOnDutyTech() {
    const onDutyUsers = users.filter(u => u.onDuty !== false);
    if (onDutyUsers.length === 0) return null;
    let best = onDutyUsers[0];
    let bestLoad = Infinity;
    for (const u of onDutyUsers) {
        const load = ticketsStore.filter(t => t.status !== 'resolved' && t.assignedTo === u.id).length;
        if (load < bestLoad) {
            bestLoad = load;
            best = u;
        }
    }
    return best;
}

function createHelpDeskTicket(fields) {
    const now = new Date().toISOString();
    const num = Math.floor(1000 + Math.random() * 9000);
    const dev = fields.deviceId ? devicesRegistry.get(fields.deviceId) : null;
    const priority = ALLOWED_TICKET_PRIORITY.has(fields.priority) ? fields.priority : 'normal';
    const description = String(fields.description || fields.subject || '').trim().slice(0, 3000);
    const requester = String(fields.requester || fields.windowsUser || 'Employee').trim().slice(0, 64);
    const snapshot = (typeof fields.snapshot === 'string' && fields.snapshot.startsWith('data:image/') && fields.snapshot.length <= 350000)
        ? fields.snapshot
        : '';

    const autoTech = pickFreeOnDutyTech();

    const ticket = {
        id: `TCK-${num}`,
        deviceId: fields.deviceId || (dev ? dev.id : ''),
        hostname: String(fields.hostname || (dev && dev.hostname) || 'Unknown-PC').slice(0, 64),
        alias: (dev && dev.alias) || '',
        ip: String(fields.ip || (dev && dev.ip) || '127.0.0.1').slice(0, 64),
        os: String(fields.os || (dev && dev.os) || 'Windows').slice(0, 64),
        windowsUser: String(fields.windowsUser || requester).slice(0, 64),
        requester,
        subject: String(fields.subject || 'Support Request').trim().slice(0, 120),
        priority,
        status: 'open',
        assignedTo: autoTech ? autoTech.id : null,
        assignedToName: autoTech ? autoTech.name : null,
        metrics: {
            cpu: Number(fields.cpu ?? (dev && dev.cpu) ?? 0),
            ram: Number(fields.ram ?? (dev && dev.ram) ?? 0)
        },
        snapshot,
        messages: [
            {
                id: 'tmsg-' + crypto.randomUUID().slice(0, 8),
                sender: 'user',
                author: requester,
                text: description || 'Requested technician support.',
                timestamp: now
            }
        ],
        createdAt: now,
        updatedAt: now
    };
    ticketsStore.unshift(ticket);
    if (ticketsStore.length > 250) ticketsStore.pop();
    saveTicketsToDisk();
    return ticket;
}

const ALLOWED_TAG_COLORS = new Set(['blue', 'emerald', 'amber', 'rose', 'violet', 'indigo', 'slate']);

function loadDeviceMetaFromDisk() {
    try {
        if (fs.existsSync(deviceMetaFilePath)) {
            const raw = fs.readFileSync(deviceMetaFilePath, 'utf8');
            const obj = JSON.parse(raw);
            if (obj && typeof obj === 'object') {
                for (const [id, meta] of Object.entries(obj)) {
                    deviceMetaMap.set(id, meta);
                }
            }
        }
    } catch (e) {
        console.error('Failed to load device metadata from disk:', e);
    }
}
loadDeviceMetaFromDisk();

function saveDeviceMetaToDisk() {
    try {
        fs.writeFileSync(deviceMetaFilePath, JSON.stringify(Object.fromEntries(deviceMetaMap.entries()), null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save device metadata to disk:', e);
    }
}

function applyMetaToDevice(dev) {
    if (!dev) return dev;
    const saved = deviceMetaMap.get(dev.id);
    const defaultDemoMeta = dev.id === DEMO_DEVICE_ID ? {
        alias: 'Front Desk Win11',
        tags: [{ label: 'Office', color: 'blue' }, { label: 'Win11', color: 'indigo' }],
        notes: 'Demo machine for testing aliases, color tags, tech notes, and live support chat.'
    } : null;
    const meta = saved || defaultDemoMeta || {};
    dev.alias = meta.alias || '';
    dev.tags = Array.isArray(meta.tags) ? meta.tags : [];
    dev.notes = meta.notes || '';
    dev.metaUpdatedAt = meta.updatedAt || null;
    dev.metaUpdatedBy = meta.updatedBy || null;
    return dev;
}

function pushSupportChatMsg(deviceId, entry) {
    if (!supportChatHistory.has(deviceId)) supportChatHistory.set(deviceId, []);
    const list = supportChatHistory.get(deviceId);
    list.push(entry);
    if (list.length > 50) list.shift();
    return entry;
}

function ensureDemoDevice() {
    if (process.env.FLEETDECK_ENABLE_DEMO !== 'true') return;
    const dev = applyMetaToDevice({
        id: DEMO_DEVICE_ID,
        hostname: 'DEMO-WORKSTATION-01',
        ip: '10.24.0.15',
        os: 'Windows 11 Pro',
        cpu: 26.4,
        ram: 48.2,
        totalRam: '32 GB',
        fps: 60,
        status: 'online',
        version: CURRENT_AGENT_VERSION,
        elevated: true,
        desktop: 'Default',
        demo: true,
        lastSeen: Date.now()
    });
    devicesRegistry.set(DEMO_DEVICE_ID, dev);
}

function loadDevicesFromDisk() {
    try {
        if (fs.existsSync(devicesFilePath)) {
            const raw = fs.readFileSync(devicesFilePath, 'utf8');
            const list = JSON.parse(raw);
            for (const item of list) {
                item.status = 'offline';
                item.version = item.version || '1.0.0';
                applyMetaToDevice(item);
                devicesRegistry.set(item.id, item);
            }
            console.log(`[FleetDeck Hub] Loaded ${devicesRegistry.size} persistent enrolled device(s) from disk.`);
        }
    } catch (e) {
        console.error('Failed to load devices from disk:', e);
    }
    ensureDemoDevice();
}
loadDevicesFromDisk();

function saveDevicesToDisk() {
    try {
        const list = Array.from(devicesRegistry.values()).filter(d => !d.demo);
        fs.writeFileSync(devicesFilePath, JSON.stringify(list, null, 2), 'utf8');
    } catch (e) {
        console.error('Failed to save devices to disk:', e);
    }
}

app.post('/api/admin/devices/demo', authMiddleware, adminOnlyMiddleware, (req, res) => {
    ensureDemoDevice();
    broadcastDeviceList();
    logAudit(`${req.user.name} (admin)`, 'Enable Demo Device', 'DEMO-WORKSTATION-01', DEMO_DEVICE_ID);
    res.json({ success: true, device: devicesRegistry.get(DEMO_DEVICE_ID) });
});

// Admin Devices Management
app.get('/api/admin/devices', authMiddleware, adminOnlyMiddleware, (req, res) => {
    res.json({ 
        devices: Array.from(devicesRegistry.values()),
        currentAgentVersion: CURRENT_AGENT_VERSION
    });
});

// Fleetwide OTA Push Update Endpoint
app.post('/api/admin/ota/broadcast', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const host = sanitizeHost(req.headers.host);
    const { httpProto, wsProto } = getForwardedProto(req);
    const updateUrl = `${httpProto}://${host}/agent.py`;
    let dispatched = 0;

    for (const [clientId, sock] of agentSockets.entries()) {
        if (sock && sock.readyState === WebSocket.OPEN) {
            dispatched++;
            // 1. Native self_update packet
            sock.send(JSON.stringify({
                type: 'self_update',
                url: updateUrl,
                version: CURRENT_AGENT_VERSION
            }));

            // 2. PowerShell subsystem fallback for older agents
            const dev = devicesRegistry.get(clientId);
            const fallbackTok = sanitizeToken((dev && dev.enrolledToken) || (agentTokens[0] && agentTokens[0].token) || '');
            if ((!dev || !dev.version || dev.version !== CURRENT_AGENT_VERSION) && fallbackTok) {
                const otaCmd = `$P = "$env:ProgramData/FleetDeck/agent.py"; Invoke-WebRequest -Uri "${updateUrl}" -OutFile $P -UseBasicParsing; $py = (Get-Command python.exe, py.exe | Select-Object -ExpandProperty Source -First 1); Start-Process $py -ArgumentList @($P, "--hub", "${wsProto}://${host}", "--token", "${fallbackTok}") -WindowStyle Hidden`;
                sock.send(JSON.stringify({ type: 'exec', command: otaCmd }));
            }
        }
    }

    logAudit(`${req.user.name} (admin)`, 'OTA Fleetwide Update', `${dispatched} Active Node(s)`, `Dispatched agent v${CURRENT_AGENT_VERSION}`);
    res.json({ success: true, dispatched, version: CURRENT_AGENT_VERSION });
});

app.delete('/api/admin/devices/:id', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const { id } = req.params;
    if (!devicesRegistry.has(id)) {
        return res.status(404).json({ error: 'Device not found' });
    }
    const dev = devicesRegistry.get(id);
    const sock = agentSockets.get(id);
    if (sock && sock.readyState === WebSocket.OPEN) {
        try {
            sock.send(JSON.stringify({ type: 'unregister' }));
            sock.close();
        } catch (e) {}
    }
    agentSockets.delete(id);
    devicesRegistry.delete(id);
    deviceMetaMap.delete(id);
    supportChatHistory.delete(id);
    saveDevicesToDisk();
    saveDeviceMetaToDisk();
    logAudit(`${req.user.name} (admin)`, 'Delete Device', dev.hostname || id, `Deregistered device ${id}`);
    broadcastDeviceList();
    res.json({ success: true, deletedId: id });
});

// Update Device Alias, Tags & Technician Notes (Admin & Tech allowed)
app.put('/api/devices/:id/meta', authMiddleware, (req, res) => {
    const { id } = req.params;
    const dev = devicesRegistry.get(id);
    if (!dev) {
        return res.status(404).json({ error: 'Device not found' });
    }
    const rawAlias = typeof req.body.alias === 'string' ? req.body.alias.trim().slice(0, 64) : (dev.alias || '');
    const rawNotes = typeof req.body.notes === 'string' ? req.body.notes.slice(0, 4000) : (dev.notes || '');
    const rawTags = Array.isArray(req.body.tags) ? req.body.tags : (dev.tags || []);
    const cleanTags = [];
    const seen = new Set();
    for (const item of rawTags) {
        if (!item) continue;
        const label = String(typeof item === 'string' ? item : item.label || '').trim().slice(0, 24);
        if (!label) continue;
        const key = label.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        const color = (typeof item === 'object' && ALLOWED_TAG_COLORS.has(item.color)) ? item.color : 'blue';
        cleanTags.push({ label, color });
        if (cleanTags.length >= 6) break;
    }

    const meta = {
        alias: rawAlias,
        tags: cleanTags,
        notes: rawNotes,
        updatedAt: new Date().toISOString(),
        updatedBy: req.user.name
    };
    deviceMetaMap.set(id, meta);
    saveDeviceMetaToDisk();
    applyMetaToDevice(dev);

    logAudit(`${req.user.name} (${req.user.role})`, 'Device Metadata', dev.alias || dev.hostname, `${cleanTags.length} tag(s) updated`);
    broadcastDeviceList();
    res.json({ success: true, device: dev });
});

// Help Desk Tickets API (Authenticated On-Duty Tech & Admin Only)
app.get('/api/tickets', authMiddleware, (req, res) => {
    if (!isUserOnDuty(req.user.id)) {
        return res.json({ tickets: [], offDuty: true });
    }
    res.json({ tickets: ticketsStore, offDuty: false });
});

app.post('/api/tickets', authMiddleware, (req, res) => {
    const subject = String(req.body.subject || '').trim();
    if (!subject) {
        return res.status(400).json({ error: 'Ticket subject is required' });
    }
    const ticket = createHelpDeskTicket({
        deviceId: req.body.deviceId || '',
        hostname: req.body.hostname,
        ip: req.body.ip,
        os: req.body.os,
        windowsUser: req.body.windowsUser || req.body.requester || req.user.name,
        requester: req.body.requester || req.user.name,
        subject,
        priority: req.body.priority || 'normal',
        description: req.body.description || subject,
        cpu: req.body.cpu,
        ram: req.body.ram,
        snapshot: req.body.snapshot || ''
    });
    logAudit(`${req.user.name} (${req.user.role})`, 'New Help Ticket', `${ticket.id} (${ticket.hostname})`, ticket.subject);
    broadcastOnDutyEvent('ticket_new', { ticket });
    notifyOnDutyForTicket(ticket);
    res.json({ success: true, ticket });
});

app.post('/api/tickets/:id/reply', authMiddleware, (req, res) => {
    const ticket = ticketsStore.find(t => t.id === req.params.id);
    if (!ticket) {
        return res.status(404).json({ error: 'Ticket not found' });
    }
    const text = String(req.body.text || '').trim().slice(0, 2000);
    if (!text) {
        return res.status(400).json({ error: 'Reply text is required' });
    }
    const msg = {
        id: 'tmsg-' + crypto.randomUUID().slice(0, 8),
        sender: 'tech',
        author: req.user.name,
        role: req.user.role,
        text,
        timestamp: new Date().toISOString()
    };
    ticket.messages.push(msg);
    if (req.body.status && ALLOWED_TICKET_STATUS.has(req.body.status)) {
        ticket.status = req.body.status;
    } else if (ticket.status === 'open') {
        ticket.status = 'in_progress';
    }
    ticket.updatedAt = msg.timestamp;
    saveTicketsToDisk();

    logAudit(`${req.user.name} (${req.user.role})`, 'Ticket Reply', `${ticket.id} (${ticket.hostname})`, text.slice(0, 80));
    broadcastOnDutyEvent('ticket_update', { ticket });

    // Deliver real-time Win32 Pop-up Notification to user's Windows device
    const sock = ticket.deviceId ? agentSockets.get(ticket.deviceId) : null;
    if (sock && sock.readyState === WebSocket.OPEN) {
        sock.send(JSON.stringify({
            type: 'ticket_reply',
            ticketId: ticket.id,
            subject: ticket.subject,
            author: req.user.name,
            text,
            status: ticket.status,
            timestamp: msg.timestamp
        }));
    } else if (ticket.deviceId === DEMO_DEVICE_ID && ticket.messages.filter(m => m.sender === 'tech').length === 1) {
        // Simulate local user popup acknowledgment on Demo Workstation
        setTimeout(() => {
            const demoReply = {
                id: 'tmsg-' + crypto.randomUUID().slice(0, 8),
                sender: 'user',
                author: ticket.requester || 'Alex',
                text: `Thanks ${req.user.name}! Saw your notification popup on my screen, feel free to connect whenever ready.`,
                timestamp: new Date().toISOString()
            };
            ticket.messages.push(demoReply);
            ticket.updatedAt = demoReply.timestamp;
            saveTicketsToDisk();
            broadcastOnDutyEvent('ticket_update', { ticket });
        }, 950);
    }

    res.json({ success: true, ticket, message: msg });
});

app.get('/api/tickets/assignees', authMiddleware, (req, res) => {
    const list = users.map(u => ({
        id: u.id,
        name: u.name,
        role: u.role,
        onDuty: u.onDuty !== false
    }));
    res.json({ assignees: list });
});

app.patch('/api/tickets/:id', authMiddleware, (req, res) => {
    const ticket = ticketsStore.find(t => t.id === req.params.id);
    if (!ticket) {
        return res.status(404).json({ error: 'Ticket not found' });
    }
    if (req.body.status && ALLOWED_TICKET_STATUS.has(req.body.status)) {
        ticket.status = req.body.status;
    }
    if (req.body.priority && ALLOWED_TICKET_PRIORITY.has(req.body.priority)) {
        ticket.priority = req.body.priority;
    }
    if (Object.prototype.hasOwnProperty.call(req.body, 'assignedTo')) {
        const targetUid = req.body.assignedTo ? String(req.body.assignedTo) : '';
        if (!targetUid) {
            ticket.assignedTo = null;
            ticket.assignedToName = null;
        } else {
            const assignee = users.find(u => u.id === targetUid);
            if (!assignee) {
                return res.status(404).json({ error: 'Assignee user not found' });
            }
            ticket.assignedTo = assignee.id;
            ticket.assignedToName = assignee.name;
        }
    }
    ticket.updatedAt = new Date().toISOString();
    saveTicketsToDisk();
    logAudit(`${req.user.name} (${req.user.role})`, 'Ticket Update', ticket.id, `Status: ${ticket.status}${ticket.assignedToName ? `, Assigned: ${ticket.assignedToName}` : ''}`);
    broadcastOnDutyEvent('ticket_update', { ticket });
    res.json({ success: true, ticket });
});

app.delete('/api/tickets/:id', authMiddleware, (req, res) => {
    const idx = ticketsStore.findIndex(t => t.id === req.params.id);
    if (idx === -1) {
        return res.status(404).json({ error: 'Ticket not found' });
    }
    const [removed] = ticketsStore.splice(idx, 1);
    saveTicketsToDisk();
    logAudit(`${req.user.name} (${req.user.role})`, 'Delete Ticket', removed.id, removed.subject);
    broadcastOnDutyEvent('ticket_deleted', { id: removed.id });
    res.json({ success: true, deletedId: removed.id });
});

// Multi-PC Script Library & Bulk Tag Runner (Authenticated Tech & Admin Only)
app.get('/api/scripts', authMiddleware, (req, res) => {
    res.json({ scripts: scriptsStore, runs: scriptRunsStore });
});

app.post('/api/scripts', authMiddleware, (req, res) => {
    const name = String(req.body.name || '').trim().slice(0, 80);
    const category = String(req.body.category || 'General').trim().slice(0, 40) || 'General';
    const description = String(req.body.description || '').trim().slice(0, 240);
    const command = String(req.body.command || '').trim().slice(0, 16000);
    const timeoutSec = Math.max(5, Math.min(300, Number(req.body.timeoutSec || 30) || 30));

    if (!name || !command) {
        return res.status(400).json({ error: 'Script name and PowerShell command are required' });
    }

    const now = new Date().toISOString();
    const script = {
        id: 'SCR-' + crypto.randomUUID().slice(0, 6).toUpperCase(),
        name,
        category,
        description,
        command,
        timeoutSec,
        createdAt: now,
        updatedAt: now,
        createdBy: req.user.name
    };
    scriptsStore.unshift(script);
    saveScriptsToDisk();
    logAudit(`${req.user.name} (${req.user.role})`, 'Save Script', script.name, `[${category}] ${command.slice(0, 80)}`);
    res.status(201).json({ success: true, script });
});

app.put('/api/scripts/:id', authMiddleware, (req, res) => {
    const script = scriptsStore.find(s => s.id === req.params.id);
    if (!script) {
        return res.status(404).json({ error: 'Script not found' });
    }
    const name = typeof req.body.name === 'string' ? req.body.name.trim().slice(0, 80) : script.name;
    const category = typeof req.body.category === 'string' ? (req.body.category.trim().slice(0, 40) || 'General') : (script.category || 'General');
    const description = typeof req.body.description === 'string' ? req.body.description.trim().slice(0, 240) : script.description;
    const command = typeof req.body.command === 'string' ? req.body.command.trim().slice(0, 16000) : script.command;
    const timeoutSec = req.body.timeoutSec !== undefined
        ? Math.max(5, Math.min(300, Number(req.body.timeoutSec || 30) || 30))
        : script.timeoutSec;

    if (!name || !command) {
        return res.status(400).json({ error: 'Script name and PowerShell command are required' });
    }

    script.name = name;
    script.category = category;
    script.description = description;
    script.command = command;
    script.timeoutSec = timeoutSec;
    script.updatedAt = new Date().toISOString();
    saveScriptsToDisk();
    logAudit(`${req.user.name} (${req.user.role})`, 'Update Script', script.name, `[${category}] ${timeoutSec}s`);
    res.json({ success: true, script });
});

app.delete('/api/scripts/:id', authMiddleware, (req, res) => {
    const idx = scriptsStore.findIndex(s => s.id === req.params.id);
    if (idx === -1) {
        return res.status(404).json({ error: 'Script not found' });
    }
    const [removed] = scriptsStore.splice(idx, 1);
    saveScriptsToDisk();
    logAudit(`${req.user.name} (${req.user.role})`, 'Delete Script', removed.name, removed.id);
    res.json({ success: true, deletedId: removed.id });
});

app.post('/api/scripts/run', authMiddleware, (req, res) => {
    const saved = req.body.scriptId ? scriptsStore.find(s => s.id === req.body.scriptId) : null;
    const scriptName = String(req.body.name || (saved && saved.name) || 'Ad-hoc PowerShell Script').trim().slice(0, 80);
    const command = String(req.body.command || (saved && saved.command) || '').trim().slice(0, 16000);
    const timeoutSec = Math.max(5, Math.min(300, Number(req.body.timeoutSec ?? (saved && saved.timeoutSec) ?? 30) || 30));
    const targetType = ['tag', 'selected', 'single', 'all'].includes(req.body.targetType) ? req.body.targetType : 'tag';
    const targetTag = String(req.body.tag || '').trim();
    const singleDeviceId = String(req.body.deviceId || (Array.isArray(req.body.deviceIds) && req.body.deviceIds[0]) || '').trim();
    const selectedIds = new Set(Array.isArray(req.body.deviceIds) ? req.body.deviceIds.map(String) : []);

    if (!command) {
        return res.status(400).json({ error: 'PowerShell command is required' });
    }

    const onlineDevices = Array.from(devicesRegistry.values()).filter(d => d && d.status === 'online');
    let targets = [];
    let targetSummary = 'All Online PCs';

    if (targetType === 'tag') {
        if (!targetTag) {
            return res.status(400).json({ error: 'Select a device tag to target' });
        }
        const tagLower = targetTag.toLowerCase();
        targets = onlineDevices.filter(d => Array.isArray(d.tags) && d.tags.some(t => String(t.label || '').toLowerCase() === tagLower));
        targetSummary = `Tag: ${targetTag}`;
    } else if (targetType === 'single') {
        if (!singleDeviceId) {
            return res.status(400).json({ error: 'Select an online PC to target' });
        }
        const one = onlineDevices.find(d => d.id === singleDeviceId);
        if (!one) {
            return res.status(400).json({ error: 'Selected PC is offline or not found' });
        }
        targets = [one];
        targetSummary = `Single PC: ${one.alias || one.hostname}`;
    } else if (targetType === 'selected') {
        targets = onlineDevices.filter(d => selectedIds.has(d.id));
        targetSummary = `${targets.length} selected PC(s)`;
    } else {
        targets = onlineDevices;
        targetSummary = 'All Online PCs';
    }

    if (targets.length === 0) {
        return res.status(400).json({ error: 'No online machines match the selected target' });
    }

    const now = new Date().toISOString();
    const run = {
        id: 'RUN-' + crypto.randomUUID().slice(0, 8).toUpperCase(),
        scriptId: saved ? saved.id : null,
        scriptName,
        command,
        timeoutSec,
        targetType,
        targetTag: targetType === 'tag' ? targetTag : '',
        targetSummary,
        launchedBy: req.user.name,
        status: 'running',
        startedAt: now,
        finishedAt: null,
        results: {}
    };

    for (const dev of targets) {
        run.results[dev.id] = {
            deviceId: dev.id,
            hostname: dev.hostname,
            alias: dev.alias || '',
            status: 'pending',
            exitCode: null,
            output: '',
            durationMs: 0,
            finishedAt: null
        };
    }

    scriptRunsStore.unshift(run);
    if (scriptRunsStore.length > 40) scriptRunsStore.pop();
    saveScriptRunsToDisk();
    logAudit(`${req.user.name} (${req.user.role})`, 'Bulk Script Run', `${targetSummary} (${targets.length} online)`, `${scriptName}: ${command.replace(/\s+/g, ' ').slice(0, 70)}`);
    broadcastTicketEvent('script_run_update', { run });

    for (const dev of targets) {
        if (dev.id === DEMO_DEVICE_ID) {
            setTimeout(() => {
                completeScriptTarget(run.id, dev.id, {
                    status: 'success',
                    exitCode: 0,
                    output: buildDemoScriptOutput(command),
                    durationMs: 215
                });
            }, 220);
            continue;
        }
        const sock = agentSockets.get(dev.id);
        const jobId = `${run.id}::${dev.id}`;
        if (!sock || sock.readyState !== WebSocket.OPEN) {
            completeScriptTarget(run.id, dev.id, {
                status: 'error',
                exitCode: 1,
                output: '[Agent socket disconnected before dispatch]',
                durationMs: 0
            });
            continue;
        }
        const waitMs = (timeoutSec + 5) * 1000;
        const timer = setTimeout(() => {
            completeScriptTarget(run.id, dev.id, {
                status: 'timeout',
                exitCode: 124,
                output: `[Timed out waiting for agent response after ${timeoutSec + 5}s]`,
                durationMs: waitMs
            });
        }, waitMs);
        pendingScriptTimeouts.set(jobId, timer);

        try {
            sock.send(JSON.stringify({
                type: 'script_run',
                jobId,
                command,
                timeoutSec
            }));
        } catch (err) {
            completeScriptTarget(run.id, dev.id, {
                status: 'error',
                exitCode: 1,
                output: `[Dispatch error: ${err.message}]`,
                durationMs: 0
            });
        }
    }

    res.status(201).json({ success: true, run });
});

// Duty-Gated Health Alerts & SMTP Configuration APIs
app.get('/api/alerts', authMiddleware, (req, res) => {
    if (!isUserOnDuty(req.user.id)) {
        return res.json({ alerts: [], offDuty: true });
    }
    res.json({ alerts: alertsLog, offDuty: false });
});

app.get('/api/admin/alerts/config', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const safeProfiles = (alertsConfig.smtpProfiles || []).map(p => ({
        id: p.id,
        name: p.name,
        host: p.host,
        port: p.port,
        secure: Boolean(p.secure),
        user: p.user,
        hasPass: Boolean(p.pass),
        from: p.from || '',
        purposes: Array.isArray(p.purposes) ? p.purposes : ['onboarding', 'alerts', 'tickets']
    }));
    res.json({
        config: {
            enabled: alertsConfig.enabled,
            cpuThreshold: alertsConfig.cpuThreshold,
            ramThreshold: alertsConfig.ramThreshold,
            diskThreshold: alertsConfig.diskThreshold,
            sustainedSamples: alertsConfig.sustainedSamples,
            cooldownMinutes: alertsConfig.cooldownMinutes,
            notifyTicketsByEmail: alertsConfig.notifyTicketsByEmail,
            smtpProfiles: safeProfiles,
            smtpRoutes: alertsConfig.smtpRoutes || { onboarding: '', alerts: '', tickets: '' }
        },
        onDutyRecipients: getOnDutyEmailRecipients(),
        alerts: alertsLog
    });
});

app.put('/api/admin/alerts/config', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const b = req.body || {};
    alertsConfig.enabled = b.enabled !== undefined ? Boolean(b.enabled) : alertsConfig.enabled;
    if (b.cpuThreshold !== undefined) alertsConfig.cpuThreshold = Math.max(50, Math.min(99, Number(b.cpuThreshold) || 90));
    if (b.ramThreshold !== undefined) alertsConfig.ramThreshold = Math.max(50, Math.min(99, Number(b.ramThreshold) || 90));
    if (b.diskThreshold !== undefined) alertsConfig.diskThreshold = Math.max(50, Math.min(99, Number(b.diskThreshold) || 90));
    if (b.sustainedSamples !== undefined) alertsConfig.sustainedSamples = Math.max(1, Math.min(20, Number(b.sustainedSamples) || 3));
    if (b.cooldownMinutes !== undefined) alertsConfig.cooldownMinutes = Math.max(1, Math.min(1440, Number(b.cooldownMinutes) || 15));
    if (b.notifyTicketsByEmail !== undefined) alertsConfig.notifyTicketsByEmail = Boolean(b.notifyTicketsByEmail);
    if (b.smtpRoutes && typeof b.smtpRoutes === 'object') {
        alertsConfig.smtpRoutes = {
            onboarding: String(b.smtpRoutes.onboarding || ''),
            alerts: String(b.smtpRoutes.alerts || ''),
            tickets: String(b.smtpRoutes.tickets || '')
        };
    }

    saveAlertsConfigToDisk();
    logAudit(`${req.user.name} (admin)`, 'Update Alert Settings', 'Thresholds & Routing', `Disk>=${alertsConfig.diskThreshold}% CPU>=${alertsConfig.cpuThreshold}% RAM>=${alertsConfig.ramThreshold}%`);
    res.json({ success: true });
});

const ALLOWED_SMTP_PURPOSES = new Set(['onboarding', 'alerts', 'tickets']);

app.post('/api/admin/smtp', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const b = req.body || {};
    const name = sanitizeHeaderVal(b.name || 'SMTP Profile').slice(0, 60) || 'SMTP Profile';
    const host = sanitizeHeaderVal(b.host).slice(0, 120);
    if (!host) return res.status(400).json({ error: 'SMTP host is required' });
    const purposes = Array.isArray(b.purposes) ? b.purposes.filter(x => ALLOWED_SMTP_PURPOSES.has(x)) : ['onboarding', 'alerts', 'tickets'];
    const prof = {
        id: 'SMTP-' + crypto.randomUUID().slice(0, 6).toUpperCase(),
        name,
        host,
        port: Math.max(1, Math.min(65535, Number(b.port) || 587)),
        secure: Boolean(b.secure),
        user: sanitizeHeaderVal(b.user).slice(0, 160),
        pass: typeof b.pass === 'string' && b.pass !== '********' ? b.pass : '',
        from: sanitizeHeaderVal(b.from).slice(0, 160),
        purposes
    };
    alertsConfig.smtpProfiles.push(prof);
    if (alertsConfig.smtpProfiles.length === 1) {
        alertsConfig.smtpRoutes = { onboarding: prof.id, alerts: prof.id, tickets: prof.id };
    }
    saveAlertsConfigToDisk();
    logAudit(`${req.user.name} (admin)`, 'Add SMTP Profile', prof.name, `${prof.host}:${prof.port}`);
    res.status(201).json({ success: true, profile: { ...prof, pass: undefined, hasPass: Boolean(prof.pass) } });
});

app.put('/api/admin/smtp/:id', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const prof = (alertsConfig.smtpProfiles || []).find(p => p.id === req.params.id);
    if (!prof) return res.status(404).json({ error: 'SMTP profile not found' });
    const b = req.body || {};
    if (b.name !== undefined) prof.name = sanitizeHeaderVal(b.name).slice(0, 60) || prof.name;
    if (b.host !== undefined) prof.host = sanitizeHeaderVal(b.host).slice(0, 120);
    if (b.port !== undefined) prof.port = Math.max(1, Math.min(65535, Number(b.port) || 587));
    if (b.secure !== undefined) prof.secure = Boolean(b.secure);
    if (b.user !== undefined) prof.user = sanitizeHeaderVal(b.user).slice(0, 160);
    if (b.from !== undefined) prof.from = sanitizeHeaderVal(b.from).slice(0, 160);
    if (Array.isArray(b.purposes)) prof.purposes = b.purposes.filter(x => ALLOWED_SMTP_PURPOSES.has(x));
    if (b.clearPass) prof.pass = '';
    else if (typeof b.pass === 'string' && b.pass && b.pass !== '********') prof.pass = b.pass;
    saveAlertsConfigToDisk();
    logAudit(`${req.user.name} (admin)`, 'Update SMTP Profile', prof.name, `${prof.host}:${prof.port}`);
    res.json({ success: true });
});

app.delete('/api/admin/smtp/:id', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const idx = (alertsConfig.smtpProfiles || []).findIndex(p => p.id === req.params.id);
    if (idx === -1) return res.status(404).json({ error: 'SMTP profile not found' });
    const [removed] = alertsConfig.smtpProfiles.splice(idx, 1);
    const fallbackId = alertsConfig.smtpProfiles[0] ? alertsConfig.smtpProfiles[0].id : '';
    for (const k of ['onboarding', 'alerts', 'tickets']) {
        if (alertsConfig.smtpRoutes[k] === removed.id) alertsConfig.smtpRoutes[k] = fallbackId;
    }
    saveAlertsConfigToDisk();
    logAudit(`${req.user.name} (admin)`, 'Delete SMTP Profile', removed.name, removed.id);
    res.json({ success: true });
});

app.delete('/api/admin/alerts/:id', authMiddleware, adminOnlyMiddleware, (req, res) => {
    const idx = alertsLog.findIndex(a => a.id === req.params.id);
    if (idx === -1) return res.status(404).json({ error: 'Alert not found' });
    const [removed] = alertsLog.splice(idx, 1);
    saveAlertsLogToDisk();
    logAudit(`${req.user.name} (admin)`, 'Delete Health Alert', removed.id, removed.hostname);
    res.json({ success: true, deletedId: removed.id });
});

app.post('/api/admin/alerts/test-email', authMiddleware, adminOnlyMiddleware, async (req, res) => {
    const recipients = getOnDutyEmailRecipients();
    if (recipients.length === 0) {
        return res.status(400).json({ error: 'No technicians or admins are currently On Duty with a valid email.' });
    }
    const reqProfileId = req.body && req.body.profileId;
    const smtpProf = reqProfileId
        ? (alertsConfig.smtpProfiles || []).find(p => p.id === reqProfileId)
        : getSmtpProfileForTask('alerts');
    if (!smtpProf || !smtpProf.host) {
        return res.status(400).json({ error: 'Configure an SMTP profile first before sending a test alert email.' });
    }
    try {
        await sendSmtpMail({
            host: smtpProf.host,
            port: smtpProf.port,
            secure: smtpProf.secure,
            user: smtpProf.user,
            pass: smtpProf.pass,
            from: smtpProf.from || smtpProf.user,
            toList: recipients,
            subject: `[FleetDeck] Test Email (${smtpProf.name})`,
            textBody: `FleetDeck SMTP test succeeded.\nProfile: ${smtpProf.name}\nTriggered by: ${req.user.name}\nActive On-Duty recipients: ${recipients.join(', ')}`,
            htmlBody: buildFleetDeckEmailHtml({
                badge: 'SMTP VERIFIED',
                badgeBg: '#ECFDF5',
                badgeFg: '#047857',
                title: 'SMTP Test Email Delivered',
                subtitle: `Profile: ${smtpProf.name}`,
                rows: [
                    ['Triggered By', req.user.name],
                    ['On-Duty Recipients', recipients.join(', ')],
                    ['SMTP Host', `${smtpProf.host}:${smtpProf.port}`]
                ],
                footer: 'FleetDeck Alerting • Only On-Duty technicians receive these emails.'
            })
        });
        logAudit(`${req.user.name} (admin)`, 'SMTP Test Email', recipients.join(', '), smtpProf.name);
        res.json({ success: true, recipients });
    } catch (err) {
        res.status(502).json({ error: err.message });
    }
});

// SPA UI routes so direct loads and page refreshes preserve route paths
const uiRoutes = ['/', '/fleet', '/tickets', '/scripts', '/admin', '/admin/team', '/admin/devices', '/admin/keys', '/admin/audit', '/admin/alerts'];
app.get(uiRoutes, (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'index.html'));
});

// ----------------------------------------------------
// WebSocket Hub & Streaming Engine
// ----------------------------------------------------
const VIEWER_MAX_BUFFER_BYTES = 512 * 1024;       // Drop video frames if viewer socket queues >512 KB
const VIEWER_KILL_BUFFER_BYTES = 8 * 1024 * 1024; // Terminate stalled/dead viewer socket at 8 MB
const GRID_THUMBNAIL_INTERVAL_MS = 200;           // Cap grid card previews to 5 FPS when not inspecting

function getDemoState(ws) {
    if (!ws.demoState) {
        ws.demoState = {
            cwd: 'C:\\Users\\Admin',
            lineBuf: '',
            clipboard: 'Demo clipboard text from DEMO-WORKSTATION-01',
            cols: 80,
            rows: 24
        };
    }
    return ws.demoState;
}

function sendDemoPty(ws, data) {
    if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'pty_out', id: DEMO_DEVICE_ID, data }));
    }
}

function runDemoShellCommand(state, rawCmd) {
    const cmdLine = rawCmd.trim();
    if (!cmdLine) return '';
    const lower = cmdLine.toLowerCase();
    const parts = cmdLine.split(/\s+/);
    const base = parts[0].toLowerCase();

    if (base === 'cls' || base === 'clear') {
        return '\x1b[2J\x1b[H';
    }
    if (base === 'help') {
        return 'Demo ConPTY Shell Commands:\r\n  pwd, cd <dir>, dir / ls, whoami, hostname, ipconfig, ps / Get-Process, echo <text>, cls, help\r\n';
    }
    if (base === 'pwd') {
        return `\r\nPath\r\n----\r\n${state.cwd}\r\n\r\n`;
    }
    if (base === 'hostname') {
        return 'DEMO-WORKSTATION-01\r\n';
    }
    if (base === 'whoami') {
        return 'demo-workstation-01\\admin\r\n';
    }
    if (base === 'cd' || base === 'set-location') {
        const arg = cmdLine.slice(parts[0].length).trim().replace(/^["']|["']$/g, '');
        if (!arg || arg === '~') {
            state.cwd = 'C:\\Users\\Admin';
        } else if (arg === '..') {
            const segs = state.cwd.split('\\').filter(Boolean);
            if (segs.length > 1) segs.pop();
            state.cwd = segs.length === 1 ? `${segs[0]}\\` : segs.join('\\');
        } else if (/^[A-Za-z]:\\/.test(arg)) {
            state.cwd = arg;
        } else {
            state.cwd = state.cwd.endsWith('\\') ? `${state.cwd}${arg}` : `${state.cwd}\\${arg}`;
        }
        return '';
    }
    if (base === 'dir' || base === 'ls' || base === 'get-childitem') {
        return `\r\n    Directory: ${state.cwd}\r\n\r\nMode                 LastWriteTime         Length Name\r\n----                 -------------         ------ ----\r\nd-----        12/01/2026  11:40 AM                Desktop\r\nd-----        12/01/2026  11:40 AM                Documents\r\nd-----        12/01/2026  11:42 AM                FleetDeck\r\n-a----        12/01/2026  11:45 AM           4182 notes.txt\r\n\r\n`;
    }
    if (base === 'ipconfig') {
        return '\r\nWindows IP Configuration\r\n\r\nEthernet adapter vEthernet (FleetDeck):\r\n   IPv4 Address. . . . . . . . . . . : 10.24.0.15\r\n   Subnet Mask . . . . . . . . . . . : 255.255.255.0\r\n   Default Gateway . . . . . . . . . : 10.24.0.1\r\n\r\n';
    }
    if (base === 'ps' || lower.startsWith('get-process')) {
        return '\r\nName              Id      CPU(s)  WorkingSet(MB)\r\n----              --      ------  --------------\r\npython          4812       14.22          112.4\r\ndwm             1148       38.90           84.1\r\nexplorer        3290        9.45          146.8\r\npowershell      7704        1.82           58.2\r\n\r\n';
    }
    if (base === 'echo' || base === 'write-output') {
        return cmdLine.slice(parts[0].length).trim() + '\r\n';
    }
    return `Executed in demo shell: ${cmdLine}\r\n`;
}

function handleDemoDeviceMessage(ws, data, viewerUser) {
    const dev = devicesRegistry.get(DEMO_DEVICE_ID);
    if (!dev) return false;
    const state = getDemoState(ws);
    const actorName = `${viewerUser.name} (${viewerUser.role})`;

    if (data.type === 'pty_start') {
        logAudit(actorName, 'Interactive PTY Start', dev.hostname, 'pty_start (demo)');
        state.lineBuf = '';
        state.cols = data.cols || 80;
        state.rows = data.rows || 24;
        sendDemoPty(ws, `Windows PowerShell (Interactive Demo ConPTY)\r\nType help, dir, cd Desktop, ipconfig, ps, or whoami.\r\n\r\nPS ${state.cwd}> `);
        return true;
    }
    if (data.type === 'pty_resize') {
        state.cols = data.cols || state.cols;
        state.rows = data.rows || state.rows;
        return true;
    }
    if (data.type === 'pty_stop') {
        state.lineBuf = '';
        return true;
    }
    if (data.type === 'pty_in') {
        const raw = String(data.data || '');
        for (const ch of raw) {
            if (ch === '\x03') {
                state.lineBuf = '';
                sendDemoPty(ws, `^C\r\nPS ${state.cwd}> `);
            } else if (ch === '\r' || ch === '\n') {
                const cmd = state.lineBuf;
                state.lineBuf = '';
                sendDemoPty(ws, '\r\n');
                const out = runDemoShellCommand(state, cmd);
                if (out) sendDemoPty(ws, out);
                sendDemoPty(ws, `PS ${state.cwd}> `);
            } else if (ch === '\x7f' || ch === '\b') {
                if (state.lineBuf.length > 0) {
                    state.lineBuf = state.lineBuf.slice(0, -1);
                    sendDemoPty(ws, '\b \b');
                }
            } else if (ch === '\t') {
                const candidates = ['Get-Process', 'ipconfig', 'whoami', 'hostname', 'dir', 'cd ', 'pwd', 'cls', 'help'];
                const hit = candidates.find(c => c.toLowerCase().startsWith(state.lineBuf.toLowerCase()) && state.lineBuf.length > 0);
                if (hit) {
                    const rest = hit.slice(state.lineBuf.length);
                    state.lineBuf += rest;
                    sendDemoPty(ws, rest);
                }
            } else if (ch >= ' ') {
                state.lineBuf += ch;
                sendDemoPty(ws, ch);
            }
        }
        return true;
    }
    if (data.type === 'clipboard_set') {
        state.clipboard = String(data.text || '');
        ws.send(JSON.stringify({ type: 'clipboard_update', id: DEMO_DEVICE_ID, text: state.clipboard }));
        return true;
    }
    if (data.type === 'clipboard_get') {
        ws.send(JSON.stringify({ type: 'clipboard_update', id: DEMO_DEVICE_ID, text: state.clipboard }));
        return true;
    }
    if (data.type === 'input_macro') {
        logAudit(actorName, `Macro: ${data.macro}`, dev.hostname, 'input_macro (demo)');
        if (data.macro === 'win_l' || data.macro === 'ctrl_alt_del') {
            dev.desktop = 'Winlogon';
        } else if (dev.desktop === 'Winlogon' && data.macro === 'win_d') {
            dev.desktop = 'Default';
        }
        const payload = JSON.stringify({ type: 'telemetry', id: DEMO_DEVICE_ID, cpu: dev.cpu, ram: dev.ram, elevated: true, desktop: dev.desktop });
        for (const v of viewers) {
            if (v.readyState === WebSocket.OPEN) v.send(payload);
        }
        return true;
    }
    if (data.type === 'input_text' || data.type === 'input_mouse' || data.type === 'input_key' || data.type === 'input_reset' || data.type === 'select_monitor') {
        return true;
    }
    if (data.type === 'action') {
        logAudit(actorName, `Action: ${data.action}`, dev.hostname, 'Demo executed');
        if (data.action === 'reboot') {
            dev.status = 'rebooting';
            broadcastDeviceList();
            setTimeout(() => {
                const d = devicesRegistry.get(DEMO_DEVICE_ID);
                if (d) {
                    d.status = 'online';
                    d.lastSeen = Date.now();
                    broadcastDeviceList();
                }
            }, 2200);
        }
        return true;
    }
    if (data.type === 'send_cmd') {
        const out = runDemoShellCommand(state, String(data.command || ''));
        ws.send(JSON.stringify({ type: 'cmd_res', id: DEMO_DEVICE_ID, output: out, error: '' }));
        return true;
    }
    return false;
}

wss.on('connection', (ws, req) => {
    let clientType = null;
    let clientId = null;
    let viewerUser = null;

    ws.isAlive = true;
    ws.viewerState = { activeId: null, audio: false, webrtc: false, hidden: false, view: 'fleet' };
    ws.lastThumbSent = new Map();
    ws.lastDemandKey = null;

    ws.on('pong', () => {
        ws.isAlive = true;
    });

    ws.on('error', () => {
        // Handled cleanly via close/terminate
    });

    ws.on('message', (message, isBinary) => {
        if (isBinary) {
            // Audio frame: [0xAA][1 byte idLen][idLen bytes deviceId][PCM bytes]
            // Video frame: [1 byte idLen][idLen bytes deviceId][JPEG bytes]
            if (clientType === 'agent' && message.length > 2 && viewers.size > 0) {
                const firstByte = message[0];
                const isAudio = firstByte === 0xAA;
                const idLen = isAudio ? message[1] : firstByte;
                const idOffset = isAudio ? 2 : 1;
                if (idLen === 0 || idOffset + idLen >= message.length) return;
                const deviceId = message.toString('utf8', idOffset, idOffset + idLen);
                const now = Date.now();

                for (const viewer of viewers) {
                    if (viewer.readyState !== WebSocket.OPEN) continue;

                    // Backpressure protection: drop frames or reap stalled sockets
                    if (viewer.bufferedAmount > VIEWER_KILL_BUFFER_BYTES) {
                        console.warn('[VIEWER TERMINATED] Send buffer exceeded 8 MB limit');
                        viewers.delete(viewer);
                        try { viewer.terminate(); } catch (e) {}
                        continue;
                    }
                    if (viewer.bufferedAmount > VIEWER_MAX_BUFFER_BYTES) {
                        continue;
                    }

                    const vs = viewer.viewerState;
                    if (vs && vs.hidden) continue;
                    if (isAudio) {
                        // Only forward audio to viewers actively listening to this device
                        if (!vs || !vs.audio || vs.activeId !== deviceId) continue;
                    } else if (vs) {
                        if (vs.activeId === deviceId) {
                            // Skip redundant JPEG frames while WebRTC H.264 stream is active
                            if (vs.webrtc) continue;
                        } else {
                            if (vs.view && vs.view !== 'fleet') continue;
                            // Throttle background grid thumbnail previews to 5 FPS
                            const last = viewer.lastThumbSent.get(deviceId) || 0;
                            if (now - last < GRID_THUMBNAIL_INTERVAL_MS) continue;
                            viewer.lastThumbSent.set(deviceId, now);
                        }
                    }

                    viewer.send(message, { binary: true });
                }
            }
            return;
        }

        try {
            const data = JSON.parse(message.toString());

            // 1. Agent Registration (Enrollment Token Required)
            if (data.type === 'register_agent') {
                const providedToken = sanitizeToken(data.token);
                const matchedToken = agentTokens.find(t => {
                    if (!providedToken || !t.token) return false;
                    const a = Buffer.from(providedToken);
                    const b = Buffer.from(t.token);
                    return a.length === b.length && crypto.timingSafeEqual(a, b);
                });

                if (!matchedToken) {
                    console.warn(`[AGENT REJECTED] Invalid or missing enrollment token from ${data.hostname || 'unknown'}`);
                    ws.send(JSON.stringify({ type: 'auth_error', error: 'Invalid enrollment token' }));
                    ws.close(1008, 'Invalid enrollment token');
                    return;
                }

                clientType = 'agent';
                clientId = String(data.id || '').slice(0, 128);
                if (!clientId) {
                    ws.close(1008, 'Missing device ID');
                    return;
                }
                const remoteIp = (ws._socket && ws._socket.remoteAddress ? ws._socket.remoteAddress.replace(/^.*:/, '') : '127.0.0.1');

                // Collapse any older duplicate entries for the same hostname
                for (const [oldId, oldDev] of devicesRegistry.entries()) {
                    if (oldId !== clientId && oldDev.hostname && oldDev.hostname.toLowerCase() === (data.hostname || '').toLowerCase()) {
                        devicesRegistry.delete(oldId);
                        agentSockets.delete(oldId);
                    }
                }

                let dev = devicesRegistry.get(clientId);
                const isNewEnrollment = !dev;
                if (!dev) {
                    dev = {
                        id: clientId,
                        hostname: data.hostname || 'Unknown-PC',
                        ip: data.ip || remoteIp,
                        os: data.os || 'Windows 11 Pro',
                        cpu: data.cpu || 0,
                        ram: data.ram || 0,
                        totalRam: data.totalRam || '16 GB',
                        fps: data.fps || 60,
                        status: 'online',
                        version: data.version || '1.0.0',
                        elevated: Boolean(data.elevated),
                        desktop: String(data.desktop || 'Default'),
                        lastSeen: Date.now()
                    };
                    applyMetaToDevice(dev);
                    devicesRegistry.set(clientId, dev);
                } else {
                    dev.hostname = data.hostname || dev.hostname;
                    dev.ip = data.ip || remoteIp;
                    dev.os = data.os || dev.os;
                    dev.totalRam = data.totalRam || dev.totalRam;
                    dev.fps = data.fps || dev.fps;
                    dev.status = 'online';
                    dev.version = data.version || dev.version || '1.0.0';
                    dev.elevated = Boolean(data.elevated);
                    dev.desktop = String(data.desktop || dev.desktop || 'Default');
                    dev.lastSeen = Date.now();
                    dev.cpu = data.cpu || dev.cpu;
                    dev.ram = data.ram || dev.ram;
                }

                if (isNewEnrollment) {
                    matchedToken.uses = (matchedToken.uses || 0) + 1;
                    saveTokensToDisk();
                }

                agentSockets.set(clientId, ws);
                saveDevicesToDisk();

                console.log(`[AGENT CONNECTED] ${dev.hostname} (${clientId}) - Version: ${dev.version}`);

                // Auto-Push OTA Update if agent is outdated
                if (dev.version !== CURRENT_AGENT_VERSION) {
                    const host = sanitizeHost(req.headers.host);
                    const { httpProto, wsProto } = getForwardedProto(req);
                    const updateUrl = `${httpProto}://${host}/agent.py`;
                    console.log(`[OTA AUTO-UPGRADE] Pushing v${CURRENT_AGENT_VERSION} to ${dev.hostname} (currently on v${dev.version})...`);
                    
                    ws.send(JSON.stringify({
                        type: 'self_update',
                        url: updateUrl,
                        version: CURRENT_AGENT_VERSION
                    }));

                    // Fallback for older agents that lack self_update handler
                    if (!data.version || data.version.startsWith('1.') || data.version === '2.0.0') {
                        const otaCmd = `$P = "$env:ProgramData/FleetDeck/agent.py"; Invoke-WebRequest -Uri "${updateUrl}" -OutFile $P -UseBasicParsing; $py = (Get-Command python.exe, py.exe | Select-Object -ExpandProperty Source -First 1); Start-Process $py -ArgumentList @($P, "--hub", "${wsProto}://${host}", "--token", "${matchedToken.token}") -WindowStyle Hidden`;
                        setTimeout(() => {
                            if (ws.readyState === WebSocket.OPEN) {
                                ws.send(JSON.stringify({ type: 'exec', command: otaCmd }));
                            }
                        }, 1000);
                    }
                }

                broadcastDeviceList();
                syncAgentDemand(clientId, ws);
                return;
            }

            // 2. Viewer Registration (Authenticated Session Required)
            if (data.type === 'register_viewer') {
                const sess = (data.token && sessions.has(data.token)) ? sessions.get(data.token) : null;
                if (!sess || (sess.expiresAt && Date.now() > sess.expiresAt)) {
                    if (data.token && sess) {
                        sessions.delete(data.token);
                        saveSessionsToDisk();
                    }
                    ws.send(JSON.stringify({ type: 'auth_error', error: 'Authentication required' }));
                    ws.close(1008, 'Authentication required');
                    return;
                }

                clientType = 'viewer';
                const liveViewer = users.find(u => u.id === sess.user.id);
                viewerUser = liveViewer ? toSafeUser(liveViewer) : sess.user;
                ws.viewerUser = viewerUser;
                viewers.add(ws);
                console.log(`[VIEWER CONNECTED] ${viewerUser.name} (${viewerUser.role}). Active viewers: ${viewers.size}`);
                sendDeviceListTo(ws);
                syncAllAgentDemands();
                return;
            }

            // 2b. Viewer Stream & Audio Subscription State
            if (data.type === 'viewer_state' && clientType === 'viewer' && viewerUser) {
                ws.viewerState = {
                    activeId: data.activeId || null,
                    audio: Boolean(data.audio),
                    webrtc: Boolean(data.webrtc),
                    hidden: Boolean(data.hidden),
                    view: data.view === 'admin' ? 'admin' : 'fleet'
                };
                syncAllAgentDemands();
                return;
            }

            // 3. Agent Telemetry
            if (data.type === 'telemetry' && clientType === 'agent') {
                const dev = devicesRegistry.get(clientId);
                if (dev) {
                    dev.cpu = data.cpu;
                    dev.ram = data.ram;
                    if (data.disk !== undefined) dev.disk = Number(data.disk);
                    if (data.diskFreeGb !== undefined) dev.diskFreeGb = Number(data.diskFreeGb);
                    if (typeof data.elevated === 'boolean') dev.elevated = data.elevated;
                    if (data.desktop) dev.desktop = String(data.desktop);
                    dev.status = 'online';
                    dev.lastSeen = Date.now();

                    evaluateDeviceTelemetryAlerts(dev, data);

                    const payload = JSON.stringify({
                        type: 'telemetry',
                        id: clientId,
                        cpu: data.cpu,
                        ram: data.ram,
                        disk: dev.disk,
                        diskFreeGb: dev.diskFreeGb,
                        elevated: dev.elevated,
                        desktop: dev.desktop
                    });
                    for (const v of viewers) {
                        if (v.readyState === WebSocket.OPEN) v.send(payload);
                    }
                }
                return;
            }

            // 4. Command Output from Agent
            if (data.type === 'cmd_res' && clientType === 'agent') {
                const payload = JSON.stringify({
                    type: 'cmd_res',
                    id: clientId,
                    output: data.output,
                    error: data.error
                });
                for (const v of viewers) {
                    if (v.readyState === WebSocket.OPEN) v.send(payload);
                }
                return;
            }

            // 4b. Interactive PTY, Clipboard & File Transfer Output from Agent -> Active Viewers
            if ((data.type === 'pty_out' || data.type === 'pty_exit' || data.type === 'clipboard_update' || data.type === 'file_list_res' || data.type === 'file_upload_res' || data.type === 'file_download_res') && clientType === 'agent') {
                const payload = JSON.stringify({ ...data, id: clientId });
                for (const v of viewers) {
                    if (v.readyState === WebSocket.OPEN && v.viewerState && v.viewerState.activeId === clientId) {
                        v.send(payload);
                    }
                }
                return;
            }

            // 4c. On-Screen Support Chat Reply from Agent -> Viewers
            if (data.type === 'support_chat' && clientType === 'agent') {
                const text = String(data.text || '').trim().slice(0, 1500);
                if (!text) return;
                const msgObj = pushSupportChatMsg(clientId, {
                    id: 'chat-' + crypto.randomUUID().slice(0, 8),
                    sender: 'remote_user',
                    author: String(data.author || 'Desktop User').trim().slice(0, 64),
                    text,
                    timestamp: new Date().toISOString()
                });
                const payload = JSON.stringify({ type: 'support_chat_msg', id: clientId, message: msgObj });
                for (const v of viewers) {
                    if (v.readyState === WebSocket.OPEN) v.send(payload);
                }
                return;
            }

            // 4d. Help Desk Ticket Submission (Ctrl+H) & User Reply from Agent -> Technicians Only
            if (data.type === 'ticket_submit' && clientType === 'agent') {
                const ticket = createHelpDeskTicket({
                    deviceId: clientId,
                    hostname: data.hostname,
                    ip: data.ip,
                    os: data.os,
                    windowsUser: data.windowsUser,
                    requester: data.requester,
                    subject: data.subject,
                    priority: data.priority,
                    description: data.description,
                    cpu: data.cpu,
                    ram: data.ram,
                    snapshot: data.snapshot
                });
                logAudit(ticket.requester, 'Ctrl+H Help Request', `${ticket.id} (${ticket.hostname})`, ticket.subject);
                try { ws.send(JSON.stringify({ type: 'ticket_created', ticket })); } catch {}
                broadcastOnDutyEvent('ticket_new', { ticket });
                notifyOnDutyForTicket(ticket);
                return;
            }

            if (data.type === 'ticket_user_reply' && clientType === 'agent') {
                const ticket = ticketsStore.find(t => t.id === data.ticketId && t.deviceId === clientId);
                const text = String(data.text || '').trim().slice(0, 2000);
                if (!ticket || !text) return;
                const msg = {
                    id: 'tmsg-' + crypto.randomUUID().slice(0, 8),
                    sender: 'user',
                    author: String(data.author || ticket.requester || 'Employee').trim().slice(0, 64),
                    text,
                    timestamp: new Date().toISOString()
                };
                ticket.messages.push(msg);
                if (ticket.status === 'resolved') ticket.status = 'open';
                ticket.updatedAt = msg.timestamp;
                saveTicketsToDisk();
                logAudit(msg.author, 'Ticket User Reply', ticket.id, text.slice(0, 80));
                broadcastOnDutyEvent('ticket_update', { ticket });
                return;
            }

            // 4e. Bulk Script Result from Agent
            if (data.type === 'script_result' && clientType === 'agent') {
                const rawJobId = String(data.jobId || '');
                const sepIdx = rawJobId.indexOf('::');
                if (sepIdx <= 0) return;
                const runId = rawJobId.slice(0, sepIdx);
                const targetDevId = rawJobId.slice(sepIdx + 2);
                if (targetDevId !== clientId) return;
                completeScriptTarget(runId, clientId, {
                    status: data.ok ? 'success' : 'error',
                    exitCode: Number(data.exitCode ?? (data.ok ? 0 : 1)),
                    output: String(data.output || ''),
                    durationMs: Number(data.durationMs || 0)
                });
                return;
            }

            // 5. Machine Control: PowerShell Execution (Both Admin & Tech allowed)
            if (data.type === 'send_cmd' && clientType === 'viewer' && viewerUser) {
                if (data.targetId === DEMO_DEVICE_ID && handleDemoDeviceMessage(ws, data, viewerUser)) return;
                const sock = agentSockets.get(data.targetId);
                const dev = devicesRegistry.get(data.targetId);
                const actorName = `${viewerUser.name} (${viewerUser.role})`;
                logAudit(actorName, 'PowerShell Exec', dev ? dev.hostname : data.targetId, data.command);

                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'exec',
                        command: data.command
                    }));
                }
                return;
            }

            // 6. Machine Control: Actions (Lock, Reboot, Shutdown - Both Admin & Tech allowed)
            if (data.type === 'action' && clientType === 'viewer' && viewerUser) {
                if (data.targetId === DEMO_DEVICE_ID && handleDemoDeviceMessage(ws, data, viewerUser)) return;
                const sock = agentSockets.get(data.targetId);
                const dev = devicesRegistry.get(data.targetId);
                const actorName = `${viewerUser.name} (${viewerUser.role})`;
                logAudit(actorName, `Action: ${data.action}`, dev ? dev.hostname : data.targetId, data.param || 'Executed');

                if (data.action === 'reboot' && dev) {
                    dev.status = 'rebooting';
                    broadcastDeviceList();
                }

                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'action',
                        action: data.action,
                        param: data.param
                    }));
                }
                return;
            }

            // 7. Remote Input: Mouse Control (Move, Click, Down, Up, Wheel)
            if (data.type === 'input_mouse' && clientType === 'viewer' && viewerUser) {
                const sock = agentSockets.get(data.targetId);
                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'input_mouse',
                        action: data.action,
                        x: data.x,
                        y: data.y,
                        button: data.button,
                        deltaY: data.deltaY
                    }));
                }
                return;
            }

            // 8. Remote Input: Keyboard Control (Keydown, Keyup)
            if (data.type === 'input_key' && clientType === 'viewer' && viewerUser) {
                const sock = agentSockets.get(data.targetId);
                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'input_key',
                        action: data.action,
                        key: data.key,
                        code: data.code,
                        ctrl: data.ctrl,
                        alt: data.alt,
                        shift: data.shift
                    }));
                }
                return;
            }

            // 9. Remote Input: Reset Modifiers
            if (data.type === 'input_reset' && clientType === 'viewer' && viewerUser) {
                const sock = agentSockets.get(data.targetId);
                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({ type: 'input_reset' }));
                }
                return;
            }

            // 9a. OS Shortcut Macros, Unicode Text, Clipboard, File Transfer & Interactive PTY Relay
            if (['input_macro', 'input_text', 'clipboard_set', 'clipboard_get', 'pty_start', 'pty_in', 'pty_resize', 'pty_stop', 'file_list', 'file_upload', 'file_download'].includes(data.type) && clientType === 'viewer' && viewerUser) {
                if (data.targetId === DEMO_DEVICE_ID && handleDemoDeviceMessage(ws, data, viewerUser)) return;
                const sock = agentSockets.get(data.targetId);
                if (data.type === 'pty_start' || data.type === 'input_macro') {
                    const dev = devicesRegistry.get(data.targetId);
                    logAudit(`${viewerUser.name} (${viewerUser.role})`, data.type === 'pty_start' ? 'Interactive PTY Start' : `Macro: ${data.macro}`, dev ? dev.hostname : data.targetId, data.type);
                }
                if (sock && sock.readyState === WebSocket.OPEN) {
                    const forward = { ...data };
                    delete forward.targetId;
                    sock.send(JSON.stringify(forward));
                }
                return;
            }

            // 9b. Multi-Monitor Display Switching
            if (data.type === 'select_monitor' && clientType === 'viewer' && viewerUser) {
                const sock = agentSockets.get(data.targetId);
                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'select_monitor',
                        index: data.index
                    }));
                }
                return;
            }

            // 9c. Support Chat History Request & Viewer -> Agent Message
            if (data.type === 'support_history' && clientType === 'viewer' && viewerUser && data.targetId) {
                ws.send(JSON.stringify({
                    type: 'support_history',
                    id: data.targetId,
                    messages: supportChatHistory.get(data.targetId) || []
                }));
                return;
            }

            if (data.type === 'support_chat' && clientType === 'viewer' && viewerUser && data.targetId) {
                const text = String(data.text || '').trim().slice(0, 1500);
                if (!text) return;
                const dev = devicesRegistry.get(data.targetId);
                const msgObj = pushSupportChatMsg(data.targetId, {
                    id: 'chat-' + crypto.randomUUID().slice(0, 8),
                    sender: 'tech',
                    author: viewerUser.name,
                    role: viewerUser.role,
                    text,
                    prompt: data.prompt !== false,
                    timestamp: new Date().toISOString()
                });
                logAudit(`${viewerUser.name} (${viewerUser.role})`, 'Support Chat', dev ? (dev.alias || dev.hostname) : data.targetId, text.slice(0, 80));

                const broadcastPayload = JSON.stringify({ type: 'support_chat_msg', id: data.targetId, message: msgObj });
                for (const v of viewers) {
                    if (v.readyState === WebSocket.OPEN) v.send(broadcastPayload);
                }

                if (data.targetId === DEMO_DEVICE_ID) {
                    setTimeout(() => {
                        const demoReply = pushSupportChatMsg(DEMO_DEVICE_ID, {
                            id: 'chat-' + crypto.randomUUID().slice(0, 8),
                            sender: 'remote_user',
                            author: 'Alex (Local User)',
                            text: `Got it ("${text.slice(0, 48)}"). Screen is ready whenever you need.`,
                            timestamp: new Date().toISOString()
                        });
                        const replyPayload = JSON.stringify({ type: 'support_chat_msg', id: DEMO_DEVICE_ID, message: demoReply });
                        for (const v of viewers) {
                            if (v.readyState === WebSocket.OPEN) v.send(replyPayload);
                        }
                    }, 850);
                    return;
                }

                const sock = agentSockets.get(data.targetId);
                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'support_chat',
                        author: viewerUser.name,
                        text,
                        prompt: data.prompt !== false
                    }));
                }
                return;
            }

            // 10. WebRTC & H.264 Video Signaling
            if (data.type === 'webrtc_offer' && clientType === 'viewer' && viewerUser) {
                const sock = agentSockets.get(data.targetId);
                if (sock && sock.readyState === WebSocket.OPEN) {
                    sock.send(JSON.stringify({
                        type: 'webrtc_offer',
                        sdp: data.sdp,
                        viewerId: data.viewerId || 'default'
                    }));
                }
                return;
            }

            if (data.type === 'webrtc_answer' && clientType === 'agent') {
                const payload = JSON.stringify({
                    type: 'webrtc_answer',
                    id: clientId,
                    sdp: data.sdp
                });
                for (const v of viewers) {
                    if (v.readyState === WebSocket.OPEN) v.send(payload);
                }
                return;
            }

            if (data.type === 'webrtc_ice') {
                if (clientType === 'viewer' && viewerUser) {
                    const sock = agentSockets.get(data.targetId);
                    if (sock && sock.readyState === WebSocket.OPEN) {
                        sock.send(JSON.stringify({
                            type: 'webrtc_ice',
                            candidate: data.candidate
                        }));
                    }
                } else if (clientType === 'agent') {
                    const payload = JSON.stringify({
                        type: 'webrtc_ice',
                        id: clientId,
                        candidate: data.candidate
                    });
                    for (const v of viewers) {
                        if (v.readyState === WebSocket.OPEN) v.send(payload);
                    }
                }
                return;
            }

        } catch (err) {
            console.error('WS Error:', err);
        }
    });

    ws.on('close', () => {
        if (clientType === 'agent') {
            console.log(`[AGENT DISCONNECTED] ${clientId}`);
            if (agentSockets.get(clientId) === ws) {
                agentSockets.delete(clientId);
                const dev = devicesRegistry.get(clientId);
                if (dev) {
                    // Machine disconnected (e.g. during restart or network change) - DO NOT DELETE
                    dev.status = 'offline';
                    dev.lastSeen = Date.now();
                    saveDevicesToDisk();
                }
                broadcastDeviceList();
            }
        } else if (clientType === 'viewer') {
            viewers.delete(ws);
            ws.lastThumbSent.clear();
            syncAllAgentDemands();
        }
    });
});

function computeAgentDemand(deviceId) {
    let mode = 'idle';
    let audio = false;
    for (const v of viewers) {
        if (v.readyState !== WebSocket.OPEN) continue;
        const vs = v.viewerState;
        if (!vs || vs.hidden) continue;
        if (vs.activeId === deviceId) {
            mode = 'live';
            if (vs.audio) audio = true;
        } else if (mode !== 'live' && (!vs.view || vs.view === 'fleet')) {
            mode = 'thumb';
        }
    }
    return { mode, audio };
}

function syncAgentDemand(deviceId, sock) {
    const target = sock || agentSockets.get(deviceId);
    if (!target || target.readyState !== WebSocket.OPEN) return;
    const demand = computeAgentDemand(deviceId);
    const key = `${demand.mode}:${demand.audio}`;
    if (target.lastDemandKey === key) return;
    target.lastDemandKey = key;
    try {
        target.send(JSON.stringify({
            type: 'stream_demand',
            mode: demand.mode,
            audio: demand.audio
        }));
    } catch (e) {}
}

function syncAllAgentDemands() {
    for (const [id, sock] of agentSockets.entries()) {
        syncAgentDemand(id, sock);
    }
}

// ----------------------------------------------------
// WebSocket Ping/Pong Dead-Socket Reaper & Session GC
// ----------------------------------------------------
setInterval(() => {
    for (const client of wss.clients) {
        if (client.isAlive === false) {
            try { client.terminate(); } catch (e) {}
            continue;
        }
        client.isAlive = false;
        try { client.ping(); } catch (e) {}
    }

    const now = Date.now();
    let sessionsPruned = false;
    for (const [token, sess] of sessions.entries()) {
        if (sess.expiresAt && now > sess.expiresAt) {
            sessions.delete(token);
            sessionsPruned = true;
        }
    }
    if (sessionsPruned) saveSessionsToDisk();
    for (const [ip, entry] of loginAttempts.entries()) {
        if (now >= entry.resetAt) {
            loginAttempts.delete(ip);
        }
    }
}, 15000);

function broadcastDeviceList() {
    const list = Array.from(devicesRegistry.values());
    const payload = JSON.stringify({ type: 'device_list', devices: list, currentVersion: CURRENT_AGENT_VERSION });
    for (const v of viewers) {
        if (v.readyState === WebSocket.OPEN) v.send(payload);
    }
}

function sendDeviceListTo(ws) {
    const list = Array.from(devicesRegistry.values());
    ws.send(JSON.stringify({ type: 'device_list', devices: list, currentVersion: CURRENT_AGENT_VERSION }));
}

// ----------------------------------------------------
// Real-Time Fleet State Heartbeat & Live Broadcaster
// ----------------------------------------------------
setInterval(() => {
    const now = Date.now();
    let stateChanged = false;
    for (const [id, dev] of devicesRegistry.entries()) {
        if (dev.demo) {
            dev.lastSeen = now;
            if (dev.status === 'online' && viewers.size > 0) {
                dev.cpu = Number((22 + Math.sin(now / 4500) * 6 + Math.random() * 3).toFixed(1));
                dev.ram = Number((47 + Math.cos(now / 7000) * 2.5 + Math.random() * 1.2).toFixed(1));
                const payload = JSON.stringify({ type: 'telemetry', id, cpu: dev.cpu, ram: dev.ram, elevated: Boolean(dev.elevated), desktop: dev.desktop || 'Default' });
                for (const v of viewers) {
                    if (v.readyState === WebSocket.OPEN) v.send(payload);
                }
            }
            continue;
        }
        const sock = agentSockets.get(id);
        const isConnected = sock && sock.readyState === WebSocket.OPEN;
        // If inactive for >8s without WebSocket connection, mark offline
        if (dev.status === 'online' && (!isConnected || (now - dev.lastSeen > 8000))) {
            dev.status = 'offline';
            stateChanged = true;
        }
    }
    if (stateChanged) {
        saveDevicesToDisk();
        broadcastDeviceList();
    }
}, 2000);

server.listen(PORT, '0.0.0.0', () => {
    console.log(`[FleetDeck Hub] Listening on port ${PORT}`);
});
