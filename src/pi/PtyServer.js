const net = require('net');
const pty = require('node-pty');
const fs = require('fs');
const yaml = require('js-yaml');
const path = require('path');
const { sessionFor } = require('./legacy.js');

const { createLogger, format, transports } = require('winston');
const { combine, timestamp, printf } = format;
const { Syslog } = require('winston-syslog');

let serialIdToPicoName = {};  // Holds the mapping of serial IDs to Pico names
let picoDevices = {};         // Tracks connected Pico devices and their sockets
let lastPicoMappingFileTime = 0;  // Tracks last modified time of PicoSerialMap file

// Load configuration from config.yaml in the current working directory
const configFilePath = path.join(__dirname, 'config.yaml');
let config = {};

try {
    const fileContents = fs.readFileSync(configFilePath, 'utf8');
    config = yaml.load(fileContents);
} catch (err) {
    console.error(`Failed to load config.yaml: ${err.message}`);
    process.exit(1);
}

// Combined custom format for timestamp and log message
const customFormat = combine(
    timestamp({
        format: () => {
            const now = new Date();
            const month = now.toLocaleString('default', { month: 'short' });
            const day = now.getDate();
            const time = now.toLocaleTimeString([], { hour12: false });
            return `${month} ${day} ${time}`;
        }
    }),
    printf(({ timestamp, message }) => {
        return `${timestamp} ${message}`;
    })
);

const syslogTransport = new Syslog({
    protocol: 'unix',
    path: config.SyslogDir,
    format: printf(({ message }) => message) // Log only the message
});

const consoleTransport = new transports.Console({
    format: customFormat
});

const fileTransport = new transports.File({ 
    filename: config.CustomlogDir,
    format: customFormat
});

// Create a logger instance
const logger = createLogger({
    transports: [
        syslogTransport,  // Log to syslog (systemd journal)
        consoleTransport, // Log to console
        fileTransport     // Log to a file
    ]
});

// Function to handle Pico connection
function handlePicoConnection(serialId, socket) {
    // Load the latest PicoSerialMap file on each connection
    loadPicoMappingFromFile();
    const picoName = serialIdToPicoName[serialId] || serialId;

    // If the serialId is not found, add it to the mapping
    if (!serialIdToPicoName[serialId]) {
        serialIdToPicoName[serialId] = picoName;
        savePicoMappingToFile();
    }

    if (picoDevices[picoName] && picoDevices[picoName].socket) {
        logger.warn(`${picoName} tcp client reconnected`);
        picoDevices[picoName].socket.destroy();  // Prevent memory leaks
    } else {
        logger.info(`${picoName} tcp client connected`);
        setupPicoPty(picoName);
    }
    // Keep the record: replacing it with a fresh object here dropped the pty
    // that setupPicoPty() had just stored, so device responses never reached
    // the pty (present on main since the heartbeat commit, 9e04e1c).
    picoDevices[picoName].socket = socket;
    return picoName;
}

// Function to load the serialIdToPicoName mapping from the PicoSerialMap file
function loadPicoMappingFromFile() {
    const picoMappingFilePath = config.PicoSerialMap;
    try {
        const stats = fs.statSync(picoMappingFilePath); // Get file stats
        const fileModifiedTime = stats.mtimeMs; // Get the last modified time in milliseconds

        // Check if the file has been modified since the last load
        if (fileModifiedTime > lastPicoMappingFileTime) {
            const fileContents = fs.readFileSync(picoMappingFilePath, 'utf8');
            const loadedMapping = yaml.load(fileContents);
            Object.assign(serialIdToPicoName, loadedMapping); // Merge with the existing mapping

            lastPicoMappingFileTime = fileModifiedTime;
            logger.info(`Pico serial id -> name mapping loaded`);
        }
    } catch (err) {
        logger.error(`Error loading Pico mapping: ${err.message}`);
    }
}

// Function to save updated serialIdToPicoName map to the PicoSerialMap file
function savePicoMappingToFile() {
    const picoMappingFilePath = config.PicoSerialMap;

    try {
        const yamlData = yaml.dump(serialIdToPicoName);
        fs.writeFileSync(picoMappingFilePath, yamlData, 'utf8');
        logger.info(`Pico mapping saved to ${picoMappingFilePath}`);
    } catch (err) {
        logger.error(`Error saving Pico mapping: ${err.message}`);
    }
}

// Setup pty for a given Pico
function setupPicoPty(picoName) {
    // encoding: null gives Buffers on 'data' and lets write() take a Buffer.
    // With node-pty's default ('utf8') every byte 0x80-0xFF was decoded to
    // U+FFFD on the way in and re-encoded as two UTF-8 bytes on the way out:
    // a GP4-GP5 loopback returned c3 bd for each of them (bench test
    // 2026-12-01, docs/bench-test-2026-11.md).
    const myPty = pty.open({ encoding: null });
    createSymlink(picoName, myPty.ptsName);
    
    if (!picoDevices[picoName]) {
        picoDevices[picoName] = {};
    }
    picoDevices[picoName].pty = myPty;
    routePtyCmdToSocket(picoName);
}

// Function to set up PTY for the Pico
function createSymlink(picoName, ptsName) {
    const symlinkPath = `${config.symlinkDir}/${picoName}`;
    try {
        // readlinkSync inspects the link itself. fs.existsSync() follows it and
        // reports false for a dangling link (the pty it points at is gone after a
        // reboot), which would send us down the "create" path and throw EEXIST.
        let currentTarget = null;
        try {
            currentTarget = fs.readlinkSync(symlinkPath);
        } catch (err) {
            if (err.code !== 'ENOENT') {
                throw err;
            }
        }

        if (currentTarget === null) {
            fs.symlinkSync(ptsName, symlinkPath);  // Nothing there, create the symlink
            logger.info(`Created symlink ${symlinkPath} -> ${ptsName}`);
        } else if (currentTarget !== ptsName) {
            fs.unlinkSync(symlinkPath);  // Stale or wrong target (incl. dangling links)
            fs.symlinkSync(ptsName, symlinkPath);
            logger.info(`Updated symlink ${symlinkPath} -> ${ptsName}`);
        } else {
            logger.info(`Symlink ${symlinkPath} -> ${ptsName} already exists`);
        }
    } catch (err) {
        logger.error(`Error creating symlink: ${err.message}`);
    }
}

// Function to remove symlink for Pico
function removeSymlink(picoName) {
    const symlinkPath = `${config.symlinkDir}/${picoName}`;
    try {
        fs.unlinkSync(symlinkPath);
        logger.info(`${picoName} symlink removed`);
    } catch (err) {
        logger.error(`Error removing symlink: ${err.message}`);
    }
}

// Bytes written to the pty go to the board inside DATA frames, exactly as
// written: the pty is byte-transparent, so no trimming and no added
// terminator. node-pty hands us strings; convert back to the raw bytes.
function routePtyCmdToSocket(picoName) {
    const myPty = picoDevices[picoName].pty;
    myPty.on('data', (data) => {
        const device = picoDevices[picoName];
        if (!device || !device.session) {
            return;
        }
        const bytes = Buffer.isBuffer(data) ? data : Buffer.from(data, 'binary');
        device.session.sendData(bytes);
        logger.info(`command to ${picoName}: ${JSON.stringify(bytes.toString('latin1'))}`);
    });
}

// A DATA payload from the board goes to the pty exactly as the device sent it.
function writePicoRespToPty(picoName, payload) {
    const myPty = picoDevices[picoName] && picoDevices[picoName].pty;
    if (myPty) {
        myPty.write(payload);
        logger.info(`Response from ${picoName}: ${JSON.stringify(payload.toString('latin1'))}`);
    }
}

// A Pico connection speaks wire protocol v1 (docs/protocol.md), or, until
// every board in the building has been redeployed, the old unframed v0. The
// first byte decides which session handles the socket (see legacy.js and the
// spec's "Cutover from v0"). The session does the parsing and the protocol
// replies; this handler only wires it to the socket, the device table and the
// pty. AcceptLegacyPicos missing from config.yaml counts as true.
const acceptLegacy = config.AcceptLegacyPicos !== false;

const server = net.createServer((socket) => {
    let picoName = null;
    let session = null;
    const peer = `${socket.remoteAddress}:${socket.remotePort}`;

    const hooks = {
        send: (buf) => { if (!socket.destroyed) socket.write(buf); },
        close: () => socket.end(),
        log: (level, msg) => logger[level](msg),
        register: (serialId, info) => {
            picoName = handlePicoConnection(serialId, socket);
            picoDevices[picoName].session = session;
            picoDevices[picoName].firmware = info;   // { fw, hash } for status/logs; fw is 'v0' for a legacy board
            return picoName;
        },
        onData: (payload) => writePicoRespToPty(picoName, payload),
    };

    socket.on('data', (data) => {
        if (!session) {
            session = sessionFor(data[0], hooks, { acceptLegacy });
            if (!session) {
                logger.warn(`${peer} does not speak wire protocol v1 and AcceptLegacyPicos is false; closing`);
                socket.destroy();
                return;
            }
            logger.info(`${peer} connected speaking protocol ${session.protocol}`);
        }
        session.receive(data);
    });

    socket.on('close', () => {
        if (picoName) {
            logger.warn(`${picoName} socket close event triggered; ignored this event`);
            if (picoDevices[picoName] && picoDevices[picoName].session === session) {
                picoDevices[picoName].session = null;
            }
        }
    });

    socket.on('error', (err) => {
        logger.error(`Socket error${picoName ? ` (${picoName})` : ''}: ${err.message}`);
    });
});

server.listen(config.TCP_PORT, () => {
    logger.info(`Server listening on TCP port ${config.TCP_PORT}`);
});

// Cleanup function for destroying pty and socket for a given pico
function cleanPicoResources(picoName) {
    const picoDevice = picoDevices[picoName];
    if (picoDevice) {
        removeSymlink(picoName);
        if (picoDevice.pty) {
            picoDevice.pty.destroy();
        }
        if (picoDevice.socket && !picoDevice.socket.destroyed) {
            picoDevice.socket.destroy();
        }
        delete picoDevices[picoName];
        logger.info(`${picoName} pty and socket destroyed`);
    } else {
        logger.info(`${picoName} device not found (pty and socket not destroyed)`);
    }
}

// Clean up all resources and exit gracefully on process termination signals
function fullCleanUp() {
    Object.keys(picoDevices).forEach((picoName) => {
        cleanPicoResources(picoName);
    });
    process.exit(0);
}

process.on('SIGINT', fullCleanUp).on('SIGTERM', fullCleanUp);