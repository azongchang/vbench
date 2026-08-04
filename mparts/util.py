import sys, os, errno, socket, select, threading

class Progress(object):
    """A context manager that prints out progress messages before and
    after an action."""

    def __init__(self, msg, done = "done"):
        self.__msg = msg
        self.__done = done

    def __enter__(self):
        print >> sys.stderr, "%s..." % self.__msg

    def __exit__(self, typ, value, traceback):
        if typ == None:
            print >> sys.stderr, "%s... %s" % (self.__msg, self.__done)
        else:
            print >> sys.stderr, "%s... FAILED (%s)" % (self.__msg, value)

SUPPORTED_SSRFS_MKFS_TYPES = ("ext4_no_jnl", "f2fs")

# Prefer the env.sh-managed memory disk when SSRFS_DEV_TYPE=mem.
_env_dev_type = os.environ.get("SSRFS_DEV_TYPE", "").strip().lower()
_env_dev_path = os.environ.get("SSRFS_DEV_PATH", "")

LOOPDEV     = (_env_dev_path if _env_dev_type == "mem" and _env_dev_path
               else os.environ.get("SSRFS_LOOP_DEV", "/dev/loop2"))
NVMEDEV     = os.environ.get("SSRFS_NVME_DEV", "/dev/nvme0n1p1")
SSDDEV      = os.environ.get("SSRFS_SSD_DEV", "/dev/sdc1")
HDDDEV      = os.environ.get("SSRFS_HDD_DEV", "/dev/sdd1")
JNLMED      = "/dev/sdx"
DISK_SIZE   = os.environ.get("SSRFS_DISK_SIZE", "32G")

MEDIUM = {
    "ssd": SSDDEV,
    "hdd": HDDDEV,
    "nvme":NVMEDEV,
    "mem": LOOPDEV,
}

ENV_MEDIUM = {
    "ssd": "SSRFS_SSD_DEV",
    "hdd": "SSRFS_HDD_DEV",
    "nvme": "SSRFS_NVME_DEV",
    "mem": "SSRFS_DEV_PATH",
}

CURRPATH = os.path.abspath(".")
TMPPATH = os.path.join(CURRPATH, ".tmp")
DISKPATH = os.path.join(TMPPATH, "disk.img")
MOSPATH = "/tmp/mosbench"

def _repoRoot():
    modulePath = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(modulePath, "..", "..", ".."))

def _mkfsScriptPath():
    overridePath = os.environ.get("SSRFS_MKFS_SCRIPT")
    if overridePath:
        return overridePath

    rootPath = os.environ.get("SSRFS_ROOT_DIR")
    if not rootPath:
        rootPath = _repoRoot()
    return os.path.join(rootPath, "utils", "scripts", "mkfs.sh")

def _shellJoin(argv):
    import pipes
    return " ".join([pipes.quote(str(arg)) for arg in argv])

def _normalizeMedium(medium):
    if medium is None:
        return None
    return str(medium).strip().lower()

def _resolveMediumDevice(medium):
    mediumType = _normalizeMedium(medium)
    if mediumType in ("tmpfs", "mem"):
        # Use the env-provided loop device (mem) or fall back to tmpfs path
        envDevPath = os.environ.get("SSRFS_DEV_PATH")
        if envDevPath and os.path.exists(envDevPath):
            return envDevPath
        return medium

    envMediumKey = ENV_MEDIUM.get(mediumType)
    if envMediumKey:
        envMediumPath = os.environ.get(envMediumKey)
        if envMediumPath:
            return envMediumPath

    envDevPath = os.environ.get("SSRFS_DEV_PATH")
    envDevType = _normalizeMedium(os.environ.get("SSRFS_DEV_TYPE"))
    if envDevPath and (not envDevType or envDevType == mediumType):
        return envDevPath

    return MEDIUM.get(mediumType)

def __execCmd(cmd):
    import subprocess
    p = subprocess.Popen(cmd, shell = True,
            stdout = None, stderr = None)
    p.wait()
    return p

def _attachLoopdev(loopdev, target):
    return __execCmd("sudo losetup %s %s" %
            (loopdev, target)).returncode == 0

def _attachLoopdevFind(target):
    """Attach target to a free loop device; returns the device path."""
    import subprocess
    try:
        out = subprocess.check_output(
            ["sudo", "losetup", "--find", "--show", target])
        return out.strip()
    except subprocess.CalledProcessError:
        return None

def _detachLoopdev(loopdev = LOOPDEV):
    return __execCmd("sudo losetup -d %s" % (loopdev))

def _createDisk(target):
    __execCmd("dd if=/dev/zero of=%s bs=1G "
            "count=1024000" % (target))

def _mount_tmpfs(fsType, mnt_path, testPath):
    # If env.sh already set up a memory disk, reuse it.
    env_dev_type = os.environ.get("SSRFS_DEV_TYPE", "").strip().lower()
    env_dev_path = os.environ.get("SSRFS_DEV_PATH", "")
    if env_dev_type == "mem" and env_dev_path and os.path.exists(env_dev_path):
        p = _createfsType(fsType, env_dev_path, testPath)
        if p.returncode != 0:
            raise ValueError("mkfs failed")
        return env_dev_path

    maybeMakedirs(mnt_path)
    p = __execCmd("sudo mount -t tmpfs -o mode=0777,size="
            "%s none %s" % (DISK_SIZE, mnt_path))
    if p.returncode != 0:
        raise ValueError("unable to mount")
    _createDisk(DISKPATH)
    loopdev = _attachLoopdevFind(DISKPATH)
    if not loopdev:
        raise ValueError("unable to attach loopdevice")
    p = _createfsType(fsType, loopdev, testPath)
    if p.returncode != 0:
        raise ValueError("mkfs failed")

def _umountDisk(target):
    __execCmd("sudo umount %s" % target)

def _createfsType(fsType, medium, mountPath = None):
    if fsType not in SUPPORTED_SSRFS_MKFS_TYPES:
        raise ValueError("unsupported fs type for utils/scripts/mkfs.sh: %s "
            "(supported: %s)" %
            (fsType, ", ".join(SUPPORTED_SSRFS_MKFS_TYPES)))

    mkfsScript = _mkfsScriptPath()
    if not os.path.isfile(mkfsScript):
        raise ValueError("mkfs helper script not found: %s" % mkfsScript)

    mkfsCmd = ["bash", mkfsScript, fsType, "--dev-path", medium]
    if mountPath:
        mkfsCmd.extend(["--mount-point", mountPath])
    return __execCmd(_shellJoin(mkfsCmd))

def _initalizePhysicalDisk(fsType, medium, noCPUs, testPath):
    resolvedMedium = _resolveMediumDevice(medium)
    if not resolvedMedium:
        raise ValueError("unknown medium: %s" % medium)
    p = _createfsType(fsType, resolvedMedium, testPath)
    if p.returncode is not 0:
        raise ValueError("mkfs failed")
    _createDirectoryEnv(noCPUs, resolvedMedium, fsType, testPath)

def initializeDisk(fsType, medium, noCPUs):
    # in case, if it was killed
    deinitializeDisk(fsType, medium)
    testPath = os.path.join(MOSPATH, fsType)

    if _normalizeMedium(medium) not in ("tmpfs", "mem"):
        return _initalizePhysicalDisk(fsType, medium,
                                    noCPUs, testPath)

    loopdev = _mount_tmpfs(fsType, TMPPATH, testPath)
    if not loopdev:
        loopdev = LOOPDEV
    _createDirectoryEnv(noCPUs, loopdev, fsType, testPath)

def _createDirectoryEnv(noCPUs, medium, fsType, testPath):
    __execCmd("sudo mkdir -p %s" % (testPath))
    if fsType == "ext4_no_jnl":
        p = __execCmd("sudo mount -t %s %s %s" %
                ("ext4", medium, testPath))
    elif fsType == "f2fs":
        p = __execCmd("sudo mount -t %s %s %s" %
            (fsType, medium, testPath))
    else:
        raise ValueError("unsupported fs type for vbench setup: %s" % fsType)

    if p.returncode is not 0:
        raise ValueError("mounting failed")

    # need to own the directory!
    __execCmd("sudo chown %s:%s %s/ -R" %
        (os.getuid(), os.getgid(), testPath))
    # copying what mkmounts does
    for i in range(noCPUs+1):
        maybeMakedirs(os.path.join(testPath, str(i)))
    maybeMakedirs(os.path.join(testPath, "spool"))
    baseSpoolDir = os.path.join(testPath, "spool", "input")
    maybeMakedirs(baseSpoolDir)
    for i in range(0, 10):
        maybeMakedirs(os.path.join(baseSpoolDir, str(i)))
    for i in range(ord('a'), ord('z') + 1):
        maybeMakedirs(os.path.join(baseSpoolDir, chr(i)))
        maybeMakedirs(os.path.join(baseSpoolDir, chr(i).title()))

def deinitializeDisk(fsType, medium):
    testPath = os.path.join(MOSPATH, fsType)
    if os.path.exists(testPath):
            _umountDisk(testPath)
    # Only detach loop device if we created it ourselves (not env.sh).
    if os.environ.get("SSRFS_DEV_TYPE", "").strip().lower() != "mem":
        p = _detachLoopdev()
    if os.path.exists(testPath):
                _deleteDirectory(testPath)
    if os.path.exists(TMPPATH):
        _umountDisk(TMPPATH)
        _deleteDirectory(TMPPATH)

def _deleteDirectory(p):
    """ deleting a directory with everything """
    for root, dirs, files in os.walk(p, topdown = False):
        for name in files:
            deleteFile(os.path.join(root, name))
        for name in dirs:
            os.rmdir(os.path.join(root, name))

def deleteFile(p):
    """delete a file"""
    os.remove(p)

def maybeMakedirs(p):
    """Like os.makedirs, but it is not an error for the directory
    already to already exist."""

    try:
        os.makedirs(p)
    except EnvironmentError as e:
        if e.errno != errno.EEXIST:
            raise

def dictToCmdline(dct):
    args = []
    for k, v in dct.items():
        args.append("--%s=%s" % (k, v))
    return args

def relpath(path, start=os.path.curdir):
    """Return a relative version of a path.
    Lifted from Python 2.6 os.path."""

    if not path:
        raise ValueError("no path specified")

    start_list = os.path.abspath(start).split(os.path.sep)
    path_list = os.path.abspath(path).split(os.path.sep)

    # Work out how much of the filepath is shared by start and path.
    i = len(os.path.commonprefix([start_list, path_list]))

    rel_list = [os.path.pardir] * (len(start_list)-i) + path_list[i:]
    if not rel_list:
        return os.path.curdir
    return os.path.join(*rel_list)

def isLocalhost(host):
    # Listen on a random port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("", 0))
    s.listen(1)
    s.setblocking(False)

    # Try to connect to that port on host.  This will come from a
    # random port.  For some reason, we can't use a 0 timeout, so we
    # use a really small one.
    try:
        c = socket.create_connection((host, s.getsockname()[1]), 0.01)
    except socket.error:
        return False

    # We're probably good, but accept the connection and make sure it
    # came from the right port.
    try:
        (a, _) = s.accept()
    except socket.error:
        return False
    return a.getpeername()[1] == c.getsockname()[1]

class Async(threading.Thread):
    """Execute a function asynchronously.  The caller can use sync to
    wait on and retrieve the function's result.  Inspired by Cilk's
    spawn and Haskell's par."""

    def __init__(self, fn, *args, **kwargs):
        threading.Thread.__init__(self)
        self.__fn = fn
        self.__args = args
        self.__kwargs = kwargs
        self.__result = self.__exc = None
        if 'daemon' in kwargs:
            self.setDaemon(kwargs.pop('daemon'))
        if 'threadname' in kwargs:
            self.setName(kwargs.pop('threadname'))
        self.start()

    def run(self):
        try:
            self.__result = self.__fn(*self.__args, **self.__kwargs)
        except:
            self.__exc = sys.exc_info()

    def sync(self):
        """Wait for the function call to complete.  Returns the
        function result.  If the function terminated with an
        exception, re-raises that exception in this thread."""

        self.join()
        if self.__exc:
            raise self.__exc[1].with_traceback(self.__exc[2])
        return self.__result
