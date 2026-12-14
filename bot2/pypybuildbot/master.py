
import os
import time
from buildbot.scheduler import Nightly, Triggerable
from buildbot.schedulers.forcesched import (ForceScheduler, ValidationError,
         CodebaseParameter, StringParameter, BaseParameter, UserNameParameter,
         FixedParameter, BooleanParameter)
from buildbot.buildslave import BuildSlave
from buildbot.buildslave.base import log
from buildbot.status.html import WebStatus
from buildbot.status.web import authz
from buildbot.status.web.about import AboutBuildbot
from buildbot.process.build import Build
#from buildbot import manhole
from pypybuildbot.pypylist import PyPyList, NumpyStatusList, ReleaseList
from pypybuildbot.benchresults import BenchResultList
from pypybuildbot.ircbot import IRC  # side effects
from pypybuildbot.util import we_are_debugging, isRPython, get_master_commit
from buildbot.changes import filter
from buildbot.revlinks import default_revlink_matcher
from buildbot.changes.gitpoller import GitPoller
from twisted.web.static import File

def revlink(rev, repo):
    """Link to the commit half of a 'sortable count:sha' got_revision.

    CheckGotRevision prefixes the sha with a commit count so the summary and
    download pages still sort chronologically after the move off hg; the forge
    knows nothing about that half, so drop it before building the URL.
    """
    return default_revlink_matcher(rev.rsplit(':', 1)[-1], repo)


# Forbid "force build" with empty user name
class CustomForceScheduler(ForceScheduler):
    def __init__(self, *args, **kwargs):
        ForceScheduler.__init__(self, *args, properties=[], **kwargs)

    def force(self, owner, builder_name, **kwargs):
        if not owner:
            raise ValidationError("Please write your name in the corresponding field.")
        return ForceScheduler.force(self, owner, builder_name, **kwargs)


class PyPyAboutBuildbot(AboutBuildbot):
    '''
    The stock about page, plus which commit of the buildbot2 checkout the
    master is running.

    Both values are captured when master.cfg is loaded, so the page shows what
    the running master picked up -- which is exactly the point: it is not
    necessarily what is in the checkout right now.
    '''
    def __init__(self, master_commit, config_loaded):
        AboutBuildbot.__init__(self)
        self.master_commit = master_commit
        self.config_loaded = config_loaded

    def content(self, request, cxt):
        cxt['master_commit'] = self.master_commit
        cxt['config_loaded'] = self.config_loaded
        return AboutBuildbot.content(self, request, cxt)


import re as _re
_PYPERFORMANCE_SPEC_RE = _re.compile(
    r'^('
    r'pyperformance\s*([><=!~^][^;]*)?'          # PyPI: pyperformance, pyperformance==1.2
    r'|git\+https://github\.com/python/pyperformance(@\S+)?'  # GitHub: python/pyperformance only
    r')$'
)

PYPERFORMANCE_MAX_PROCESSES = 6
PYPERFORMANCE_MAX_LOOPS_MULTIPLIER = 10
# processes * loops multiplier: more than the default run takes too long
PYPERFORMANCE_MAX_WORK = 6


def check_pyperformance_settings(kwargs):
    """Validate the processes and loops multiplier of a forced benchmark.

    Non-default values run only the JIT run of pyperformance and upload it to
    a codespeed branch named after the PyPy branch, so that must be given.
    """
    def single(key):
        value = kwargs.get(key, '')
        if isinstance(value, list):
            value = value[0] if value else ''
        return (value or '').strip()

    values = []
    for key, default, limit in (
            ('pyperformance_processes', pypybuilds.PYPERF_DEFAULT_PROCESSES,
             PYPERFORMANCE_MAX_PROCESSES),
            ('pyperformance_loops_multiplier', 1,
             PYPERFORMANCE_MAX_LOOPS_MULTIPLIER)):
        value = single(key)
        if not value:
            values.append((default, default))
            continue
        if not (value.isdigit() and 1 <= int(value) <= limit):
            raise ValidationError(
                "%s must be a number from 1 to %d: %r" % (key, limit, value))
        values.append((int(value), default))
    if all(value == default for value, default in values):
        return
    if not single('branch'):
        raise ValidationError(
            "Set the branch to use a non-default pyperformance processes or "
            "loops multiplier: the results are uploaded under a name made "
            "from it")
    work = values[0][0] * values[1][0]
    if work > PYPERFORMANCE_MAX_WORK:
        raise ValidationError(
            "pyperformance processes * loops multiplier is %d, more than %d: "
            "that takes too long" % (work, PYPERFORMANCE_MAX_WORK))


class BenchmarkForceScheduler(CustomForceScheduler):
    '''
    A ForceScheduler with extra fields: benchmark_branch and pyperformance_spec
    '''
    def __init__(self, name, builderNames,
            benchmark_branch=StringParameter(name="benchmark_branch",
                                             label="Legacy benchmark repo branch:",
                                             default="default", length=20),
            pyperformance_spec=StringParameter(name="pyperformance_spec",
                                               label="pyperformance pip specifier:",
                                               default="pyperformance", length=60),
            pyperformance_processes=StringParameter(
                name="pyperformance_processes",
                label="pyperformance JIT run, processes:",
                default="6", size=4),
            pyperformance_loops_multiplier=StringParameter(
                name="pyperformance_loops_multiplier",
                label="pyperformance JIT run, loops multiplier:",
                default="1", size=4),
            properties=[ CodebaseParameter('PyPy repo', label='PyPy Repo')],
            **kwargs):
        CustomForceScheduler.__init__(self, name, builderNames, **kwargs)
        if self.checkIfType(benchmark_branch, BaseParameter):
            self.benchmark_branch = benchmark_branch
        else:
            config.error("ForceScheduler benchmark_branch must be a StringParameter: %r" %
                         pypy_branch)
        self.all_fields.append(benchmark_branch)
        self.forcedProperties.append(benchmark_branch)
        self.all_fields.append(pyperformance_spec)
        self.forcedProperties.append(pyperformance_spec)
        for param in (pyperformance_processes,
                      pyperformance_loops_multiplier):
            self.all_fields.append(param)
            self.forcedProperties.append(param)

    def force(self, owner, builderNames=None, **kwargs):
        check_pyperformance_settings(kwargs)
        spec = kwargs.get('pyperformance_spec', 'pyperformance')
        if isinstance(spec, list):
            spec = spec[0] if spec else 'pyperformance'
        spec = spec.strip()
        if not _PYPERFORMANCE_SPEC_RE.match(spec):
            raise ValidationError(
                "pyperformance pip specifier must be 'pyperformance', "
                "'pyperformance==<version>', or "
                "'git+https://github.com/python/pyperformance@<ref>'")
        CustomForceScheduler.force(self, owner, builderNames, **kwargs)


# These three fields all end up in a shell command, so keep them to what a
# git ref and a configure line can actually contain.
_CPYTHON_REF_RE = _re.compile(r'^[A-Za-z0-9._/-]+$')
_CPYTHON_CONFIGURE_RE = _re.compile(r'^[-A-Za-z0-9_=+,./ ]*$')
# a release tag, v3.13.10, which names the branch it was cut from
_CPYTHON_VERSION_TAG_RE = _re.compile(r'^v(3\.\d+)\.\d+$')
# goes into an archive filename, so no '/' and nothing a shell would mind
_CPYTHON_RESULT_TAG_RE = _re.compile(r'^[A-Za-z0-9._-]*$')


class CPythonBenchmarkForceScheduler(CustomForceScheduler):
    '''
    Force scheduler for the CPython benchmark builder.

    The branch field is both what gets checked out and, prefixed with
    'cpython', the codespeed branch the results are uploaded under, so the two
    cannot disagree.  Leave the revision empty to benchmark the tip of the
    branch; a tag or sha is verified to be on the branch before anything is
    built.  Benchmarking your own branch off 3.12 means putting that branch's
    name here, not 3.12.

    Leaving the branch empty takes it from the revision, which must then be a
    release tag: v3.13.10 is on 3.13.
    '''
    def __init__(self, name, builderNames,
            cpython_branch=None,
            cpython_revision=StringParameter(name="cpython_revision",
                label="CPython tag or commit (empty = tip of the branch):",
                default="", required=False, length=50),
            cpython_configure_args=None,
            benchmark_branch=StringParameter(name="benchmark_branch",
                label="Legacy benchmark repo branch:",
                default="default", length=20),
            pyperformance_spec=StringParameter(name="pyperformance_spec",
                label="pyperformance pip specifier:",
                default="pyperformance", length=60),
            upload_results=BooleanParameter(name="upload_results",
                label="Upload the results to codespeed:", default=True),
            result_tag=StringParameter(name="result_tag",
                label="Archive filename tag (for build variants):",
                default="", required=False, size=30),
            **kwargs):
        # built here rather than in the signature: pypybuilds is loaded
        # further down this file, after the class body has been evaluated
        if cpython_branch is None:
            cpython_branch = StringParameter(name="cpython_branch",
                label="CPython branch (3.13, 3.14, etc):",
                default="", required=False, size=30)
        if cpython_configure_args is None:
            cpython_configure_args = StringParameter(
                name="cpython_configure_args",
                label="CPython configure flags (the build variant):",
                default=pypybuilds.DEFAULT_CPYTHON_CONFIGURE_ARGS, size=120)
        kwargs.setdefault('codebases', [CodebaseParameter(codebase='',
            hide=True,
            repository=FixedParameter(name='repository',
                default=pypybuilds.DEFAULT_CPYTHON_REPOURL))])
        CustomForceScheduler.__init__(self, name, builderNames, **kwargs)
        for param in (cpython_branch, cpython_revision,
                      cpython_configure_args, benchmark_branch,
                      pyperformance_spec, upload_results, result_tag):
            self.all_fields.append(param)
            self.forcedProperties.append(param)

    def force(self, owner, builderNames=None, **kwargs):
        def single(key, default=''):
            value = kwargs.get(key, default)
            if isinstance(value, list):
                value = value[0] if value else default
            return (value or '').strip()

        revision = single('cpython_revision')
        if revision and not _CPYTHON_REF_RE.match(revision):
            raise ValidationError("Not a valid tag or commit: %r" % revision)

        branch = single('cpython_branch')
        if not branch:
            match = _CPYTHON_VERSION_TAG_RE.match(revision)
            if not match:
                raise ValidationError(
                    "With the branch left empty, the tag it is taken from must "
                    "look like v3.13.10: %r" % revision)
            branch = match.group(1)
            kwargs['cpython_branch'] = branch
        if not _CPYTHON_REF_RE.match(branch):
            raise ValidationError("Not a valid branch name: %r" % branch)

        configure_args = single('cpython_configure_args')
        if not _CPYTHON_CONFIGURE_RE.match(configure_args):
            raise ValidationError(
                "configure flags may only contain letters, digits and "
                "-_=+,./ characters: %r" % configure_args)

        spec = single('pyperformance_spec', 'pyperformance') or 'pyperformance'
        if not _PYPERFORMANCE_SPEC_RE.match(spec):
            raise ValidationError(
                "pyperformance pip specifier must be 'pyperformance', "
                "'pyperformance==<version>', or "
                "'git+https://github.com/python/pyperformance@<ref>'")

        result_tag = single('result_tag')
        if not _CPYTHON_RESULT_TAG_RE.match(result_tag):
            raise ValidationError(
                "the archive tag may only contain letters, digits and "
                "._- characters: %r" % result_tag)

        CustomForceScheduler.force(self, owner, builderNames, **kwargs)

# Forbid "stop build" without a reason that starts with "!"
def _checkStopBuild(self, reason=""):
    if ": !" not in reason:
        raise ValidationError("Please write a reason that starts with '!'.")
    return _baseStopBuild(self, reason)
_baseStopBuild = Build.stopBuild
Build.stopBuild = _checkStopBuild


if we_are_debugging():
    channel = '#buildbot-test'
else:
    channel = '#pypy-bbot'

authz_cfg = authz.Authz(pingBuilder=False, forceBuild=True, forceAllBuilds=True,
                        stopBuild=True, stopAllBuilds=True,
                        cancelPendingBuild=True, pauseSlave=True)
# xxx could maybe also say 'default_action=True' instead of all the
# '*=True' in the line above
def run_timing(build_status):
    """Start/elapsed of the build after builder-level locks were acquired,
    i.e. from the start of the first step that ran."""
    from buildbot import util
    end = build_status.getTimes()[1]
    for s in build_status.getSteps():
        start = s.getTimes()[0]
        if start is not None:
            return {'start': time.ctime(start),
                    'elapsed': util.formatInterval((end or util.now()) - start)}
    return {'start': 'not started' if end else 'waiting for locks',
            'elapsed': '-'}


class PyPyWebStatus(WebStatus):
    def setServiceParent(self, parent):
        WebStatus.setServiceParent(self, parent)
        self.templates.globals['run_timing'] = run_timing


status = PyPyWebStatus(httpPortNumber, authz=authz_cfg)
ircbot = IRC(host="irc.libera.chat",
             nick="bbot2",
             channels=[channel],
             notify_events={
                 'started': 1,
                 'finished': 1,
             })

# pypy test summary page
summary = load('pypybuildbot.summary')
status.putChild('summary', summary.Summary(categories=['linux',
                                                       'mac',
                                                       'win',
                                                       'freebsd']))
status.putChild('nightly', PyPyList(os.path.expanduser('~/nightly'),
                                    defaultType='application/octet-stream'))
status.putChild('numpy-status', NumpyStatusList(os.path.expanduser('~/numpy_compat')))
status.putChild('benchmark-results',
                BenchResultList(os.path.expanduser('~/bench_results')))
status.putChild('pypy', ReleaseList(os.path.expanduser('~/public_html/mirror')))
# overrides the stock about page, see PyPyAboutBuildbot
status.putChild('about', PyPyAboutBuildbot(
    get_master_commit(),
    time.strftime('%a %d %b %Y %H:%M:%S %Z')))


pypybuilds = load('pypybuildbot.builds')

# all ARM buildbot configuration is in arm_master.py
# ARM = load('pypybuildbot.arm_master')

BenchmarkerLock = pypybuilds.BenchmarkerLock
Benchmarker2Lock = pypybuilds.Benchmarker2Lock
WinSlaveLock = pypybuilds.WinSlaveLock
#SpeedOldLock = pypybuilds.SpeedOldLock
Bencher4Lock = pypybuilds.Bencher4Lock
AARCH64Lock = pypybuilds.AARCH64Lock
Salsa_m1_lock = pypybuilds.Salsa_m1_lock

pypyOwnTestFactory = pypybuilds.Own()
pypyOwnTestFactoryAarch64 = pypybuilds.Own(platform="aarch64")
pypyOwnTestFactoryWin = pypybuilds.Own(platform="win32")
pypyOwnTestFactoryWin64 = pypybuilds.Own(platform="win64")
pypyJitOnlyOwnTestFactory = pypybuilds.Own(cherrypick="jit")

# OSX 32bit tests require a larger timeout to finish
pypyOwnTestFactoryOSX32 = pypybuilds.Own(timeout=3*3600) # XXX Own or RPython?

pypyRPythonTestFactory = pypybuilds.RPython()
pypyRPythonTestFactoryWin = pypybuilds.RPython(platform="win32")
pypyRPythonTestFactoryWin64 = pypybuilds.RPython(platform="win64")
pypyRPythonTestFactoryAarch64 = pypybuilds.RPython(
    timeout=3*3600,
    platform='aarch64',
)
pypyJitOnlyRPythonTestFactory = pypybuilds.RPython(cherrypick="jit")

# OSX 32bit tests require a larger timeout to finish
pypyRPythonTestFactoryOSX32 = pypybuilds.RPython(timeout=3*3600) # XXX Own or RPython?

pypyTranslatedAppLevelTestFactory = pypybuilds.Translated(lib_python=True,
                                                          app_tests=True)
pypyTranslatedAppLevelTestFactory64 = pypybuilds.Translated(lib_python=True,
                                                            app_tests=True,
                                                            platform='linux64')
pypyTranslatedAppLevelTestFactoryS390X = pypybuilds.Translated(lib_python=True,
                                                               app_tests=True,
                                                               platform='s390x')

# these are like the two above: the only difference is that they only run
# lib-python tests,not -A tests
pypyTranslatedLibPythonTestFactory = pypybuilds.Translated(lib_python=True,
                                                          app_tests=False)
pypyTranslatedLibPythonTestFactory64 = pypybuilds.Translated(lib_python=True,
                                                            app_tests=False,
                                                            platform='linux64')

pypyTranslatedAppLevelTestFactoryWin = pypybuilds.Translated(
    platform="win32",
    lib_python=True,
    app_tests=True,
    )

jit_translation_args = ['-Ojit']

pypyJITTranslatedTestFactory = pypybuilds.Translated(
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    )

pypyJITTranslatedTestFactory64 = pypybuilds.Translated(
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    platform='linux64',
    trigger='NUMPY64_scheduler',
    )

pypyJITTranslatedTestFactoryMACOS_X86_64 = pypybuilds.Translated(
    platform='macos_x86_64',
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    )

pypyJITTranslatedTestFactoryMACOS_ARM64 = pypybuilds.Translated(
    platform='macos_arm64',
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    )

pypyJITTranslatedTestFactoryWin = pypybuilds.Translated(
    platform="win32",
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    trigger='NUMPYWIN_scheduler',
    )

pypyJITTranslatedTestFactoryWin64 = pypybuilds.Translated(
    platform="win64",
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    trigger='NUMPYWIN_scheduler',
    )

pypyJITTranslatedTestFactoryFreeBSD = pypybuilds.Translated(
    platform="freebsd64",
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True,
    )

pypyJITTranslatedTestFactoryS390X = pypybuilds.Translated(
    platform='s390x',
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True)

pypyJITTranslatedTestFactoryAARCH64 = pypybuilds.Translated(
    platform='aarch64',
    translationArgs=jit_translation_args,
    targetArgs=[],
    lib_python=True,
    pypyjit=True,
    app_tests=True)

pypyJITBenchmarkFactory = pypybuilds.JITBenchmark(host='benchmarker',
                                                         upload_credentials=upload_credentials)

pypyJITBenchmarkFactory64 = pypybuilds.JITBenchmark(platform='linux64',
                                                           host='benchmarker',
                                                           postfix='-64',
                                                           upload_credentials=upload_credentials)

pypyJITBenchmark2Factory64 = pypybuilds.JITBenchmark(platform='linux64',
                                                           host='benchmarker2',
                                                           postfix='-64',
                                                           upload_credentials=upload_credentials)

cpythonBenchmark2Factory64 = pypybuilds.CPythonBenchmark2(
    platform='linux64',
    host='benchmarker2',
    upload_credentials=upload_credentials)

pypyJITBenchmarkFactory64_speed = pypybuilds.JITBenchmarkSingleRun(
    platform='linux64',
    host='speed_python',
    postfix='-64')

pypyNumpyCompatability = pypybuilds.NativeNumpyTests(platform='linux64')
pypyNumpyCompatabilityWin = pypybuilds.NativeNumpyTests(platform='win32')

#

LINUX32OWN = "own-linux-x86-32"
LINUX64OWN = "own-linux-x86-64"
AARCH64OWN = "own-linux-aarch64"
# LINUX_S390XOWN = "own-linux-s390x"
# WIN32OWN = "own-win-x86-32"
WIN64OWN = "own-win-x86-64"
MACOS64OWN = "own-macos-x86-64"
MACOSARM64OWN = "own-macos-arm64"

LINUX32RPYTHON = "rpython-linux-x86-32"
LINUX64RPYTHON = "rpython-linux-x86-64"
AARCH64RPYTHON = "rpython-linux-aarch64"
# LINUX_S390XRPYTHON = "rpython-linux-s390x"
# WIN32RPYTHON = "rpython-win-x86-32"
WIN64RPYTHON = "rpython-win-x86-64"
MACOS64RPYTHON = "rpython-macos-x86-64"
MACOSARM64RPYTHON = "rpython-macos-arm64"

#APPLVLLINUX32 = "pypy-c-app-level-linux-x86-32"
#APPLVLLINUX64 = "pypy-c-app-level-linux-x86-64"
#APPLVLWIN32 = "pypy-c-app-level-win-x86-32"

#LIBPYTHON_LINUX32 = "pypy-c-lib-python-linux-x86-32"
#LIBPYTHON_LINUX64 = "pypy-c-lib-python-linux-x86-64"

JITLINUX32 = "pypy-c-jit-linux-x86-32"
JITLINUX64 = "pypy-c-jit-linux-x86-64"
JITAARCH64 = "pypy-c-jit-linux-aarch64"
# JITLINUX_S390X = 'pypy-c-jit-linux-s390x'
JITMACOS64 = "pypy-c-jit-macos-x86-64"
JITMACOSARM64 = "pypy-c-jit-macos-arm64"
# JITWIN32 = "pypy-c-jit-win-x86-32"

# JITONLYLINUXPPC64 = "jitonly-own-linux-ppc-64"
JITBENCH64_2 = "jit-benchmark2-linux-x86-64"
CPYTHONBENCH64_2 = "cpython-benchmark2-linux-x86-64"
#NUMPY_64 = "numpy-compatibility-linux-x86-64"
#NUMPY_WIN = "numpy-compatibility-win-x86-32"

# buildbot builder
# PYPYBUILDBOT = 'pypy-buildbot'
JITFREEBSD964 = 'pypy-c-jit-freebsd-9-x86-64'

JITWIN64 = "pypy-c-jit-win-x86-64"
JITFREEBSD764 = 'pypy-c-jit-freebsd-7-x86-64'
JITFREEBSD864 = 'pypy-c-jit-freebsd-8-x86-64'
JITBENCH64_NEW = 'jit-benchmark-linux-x86-64-single-run'
inactive_slaves = [
                  {"name" : JITFREEBSD764,
                   "slavenames": [],
                   'builddir' : JITFREEBSD764,
                   'factory' : pypyJITTranslatedTestFactoryFreeBSD,
                   "category": 'freebsd64'
                   },
                  {"name": JITFREEBSD864,
                   "slavenames": [],
                   'builddir' : JITFREEBSD864,
                   'factory' : pypyJITTranslatedTestFactoryFreeBSD,
                   "category": 'freebsd64'
                   },
                  {"name" : JITFREEBSD964,
                   "slavenames": ['hybridlogic', 'tavendo-freebsd-9.2-amd64'],
                   'builddir' : JITFREEBSD964,
                   'factory' : pypyJITTranslatedTestFactoryFreeBSD,
                   "category": 'freebsd64'
                   },
                    ]
extra_opts = {'xerxes': {'keepalive_interval': 15},
             'aurora': {'max_builds': 1},
             'salsa': {'max_builds': 1},
             'hhu-raspberry-pi': {'max_builds': 1},
             'hhu-pypy-pi': {'max_builds': 1},
             'hhu-pypy-pi2': {'max_builds': 1},
             }

BuildmasterConfig = {
    'slavePortnum': slavePortnum,

    'change_source': [
        # For now, you should list here the branches on which the various Nightly run.
        # These Pollers are used to get the revision at the head in these branches
        # and then the nightly schedulers use them.  We see them in the build pages
        # in the "Revision" property.  Any build with such a "Revision" property will
        # use exactly that revision (at least in our nightly builds).
        GitPoller('https://github.com/pypy/pypy', workdir='gitpoller-workdir',
                 branches=['main','py3.12'], pollinterval=20*60),
        ],

    'schedulers': [
        # the benchmarks run on benchmarker
        # 64 bit linux tests run on bencher4.soft-dev.org.
        # 32 bit linux tests run on benchmarker.
        # windows tests run on SalsaSalsa
        Nightly("nightly-0-00", [
            # linux tests
            LINUX32OWN,                # on benchmarker4_32, uses all cores
            LINUX64OWN,                # on bencher4, uses all cores
            AARCH64OWN,
            WIN64OWN,                  # on SalsaSalsa
            MACOS64OWN,
            MACOSARM64OWN,
            # LINUX_S390XOWN,
            ], branch='main', hour=0, minute=0,
            onlyIfChanged=True,
        ),
        Nightly("nightly-0-30", [
            JITLINUX32,                # on benchmarker4_32, uses 1 core
            JITLINUX64,                # on bencher4, uses 1 core
            JITAARCH64,
            # JITLINUX_S390X,
            JITWIN64,                  # on SalsaSalsa
            #JITFREEBSD764,
            #JITFREEBSD864,
            #JITFREEBSD964,
            JITMACOS64,
            JITMACOSARM64,
            # buildbot selftest
            #PYPYBUILDBOT,
            ], branch='main', hour=0, minute=00,
            onlyIfChanged=True,
        ),
        Nightly("nightly-0-02", [
            LINUX32RPYTHON,            # on benchermarker_32, uses all cores
            LINUX64RPYTHON,            # on bencher4, uses all cores
            AARCH64RPYTHON,
            WIN64RPYTHON,              # on SalsaSalsa
            # LINUX_S390XRPYTHON,
            MACOSARM64RPYTHON,
            MACOS64RPYTHON,
            ], branch='main', hour=1, minute=30, onlyIfChanged=True,
            fileIsImportant=isRPython,
            change_filter=filter.ChangeFilter(branch='main'),
        ),

        Nightly("nightly-1-00", [
            JITBENCH64_2,              
            #JITBENCH64_NEW,            # on speed64, uses 1 core (in part exclusively)

            ], branch='main', hour=8, minute=0,
            onlyIfChanged=True,
        ),

        Nightly("nightly-1-03", [
            JITBENCH64_2,              
            #JITBENCH64_NEW,            # on speed64, uses 1 core (in part exclusively)

            ], branch='py3.12', hour=12, minute=0,
            onlyIfChanged=True,
        ),

        Triggerable("NUMPY64_scheduler", [
            #NUMPY_64,                  # uses 1 core, takes about 5min.
        ]),

        Triggerable("NUMPYWIN_scheduler", [
            #NUMPY_WIN,                  # on SalsaSalsa
        ]),

        Nightly("nightly-own-py3.12", [
            LINUX32OWN,                # on bencher4_32, uses all cores
            LINUX64OWN,                # on bencher4, uses all cores
            AARCH64OWN,
            WIN64OWN,                  # on SalsaSalsa
            MACOS64OWN,
            MACOSARM64OWN,
            ], branch="py3.12", hour=2, minute=30,
            onlyIfChanged=True
        ),
        Nightly("nightly-jit-py3.12", [
            JITLINUX32,                # on bencher4_32, uses 1 core
            JITLINUX64,                # on bencher4, uses 1 core
            JITAARCH64,
            JITMACOS64,
            JITMACOSARM64,
            JITWIN64,                  # on SalsaSalsa
            # JITLINUX_S390X,
            ], branch="py3.12", hour=3, minute=30,
            onlyIfChanged=True
        ),

        BenchmarkForceScheduler('Force Build ',
            builderNames=[
                        JITBENCH64_2,
                        JITBENCH64_NEW,
                    ], properties=[]),
        CPythonBenchmarkForceScheduler('Force CPython Benchmark',
            builderNames=[
                        CPYTHONBENCH64_2,
                    ]),
        CustomForceScheduler('Force Build',
            builderNames=[
                        # PYPYBUILDBOT,
                        LINUX32OWN,
                        LINUX64OWN,
                        AARCH64OWN,
                        # WIN32OWN,
                        LINUX32RPYTHON,
                        LINUX64RPYTHON,
                        AARCH64RPYTHON,
                        # WIN32RPYTHON,
                        WIN64RPYTHON,
                        MACOSARM64RPYTHON,
                        MACOS64RPYTHON,

                        # APPLVLLINUX32,
                        # APPLVLLINUX64,
                        # APPLVLWIN32,

                        #LIBPYTHON_LINUX32,
                        #LIBPYTHON_LINUX64,

                        JITLINUX32,
                        JITLINUX64,
                        JITAARCH64,
                        JITMACOS64,
                        JITMACOSARM64,
                        # JITWIN32,
                        #JITFREEBSD964,

                        # JITONLYLINUXPPC64,
                        # NUMPY_64,
                        # NUMPY_WIN,
                        WIN64OWN,
                        MACOS64OWN,
                        MACOSARM64OWN,
                        #JITMACOS64_2,
                        JITWIN64,
                        #JITFREEBSD764,
                        #JITFREEBSD864,

                        # LINUX_S390XOWN,
                        # LINUX_S390XRPYTHON,
                        # JITLINUX_S390X,

            ]), #  + ARM.builderNames, properties=[]),
    ], # + ARM.schedulers,

    'status': [status, ircbot],

    'slaves': [BuildSlave(name, password, **extra_opts.get(name, {}))
               for (name, password)
               in passwords.iteritems()],

    'builders': [
                  {"name": LINUX32OWN,
                   "slavenames": ["salsa_32", "benchmarker32", "benchmarker2-32"],
                   "builddir": LINUX32OWN,
                   "factory": pypyOwnTestFactory,
                   "category": 'linux32',
                   "locks": [BenchmarkerLock.access('counting'),
                             Benchmarker2Lock.access('counting')],
                  },
                  {"name": LINUX32RPYTHON,
                   "slavenames": ["salsa_32", "benchmarker32", "benchmarker2-32"],
                   "builddir": LINUX32RPYTHON,
                   "factory": pypyRPythonTestFactory,
                   "category": 'linux32',
                   "locks": [BenchmarkerLock.access('counting'),
                             Benchmarker2Lock.access('counting')],
                  },
                  {"name": LINUX64OWN,
                   #"slavenames": ["bencher4", "speed-old"],
                   "slavenames": ["bencher4", "benchmarker64"],
                   "builddir": LINUX64OWN,
                   "factory": pypyOwnTestFactory,
                   "category": 'linux64',
                   "locks": [Bencher4Lock.access('counting')],
                  },
                  {"name": MACOS64OWN,
                   "slavenames": ["salsa-m1-x86_64"],
                   "builddir": MACOS64OWN,
                   "factory": pypyOwnTestFactory,
                   "category": 'macos-x86_64',
                   "locks": [Salsa_m1_lock.access('counting')],
                  },
                  {"name": MACOSARM64OWN,
                   "slavenames": ["salsa-m1-arm64", ],
                   "builddir": MACOSARM64OWN,
                   "factory": pypyOwnTestFactory,
                   "category": 'macos-arm64',
                   "locks": [Salsa_m1_lock.access('counting')],
                  },
                  {"name": MACOS64RPYTHON,
                   "slavenames": ["salsa-m1-x86_64"],
                   "builddir": MACOS64RPYTHON,
                   "factory": pypyRPythonTestFactory,
                   "category": 'macos-x86_64',
                   "locks": [Salsa_m1_lock.access('counting')],
                  },
                  {"name": MACOSARM64RPYTHON,
                   "slavenames": ["salsa-m1-arm64", ],
                   "builddir": MACOSARM64RPYTHON,
                   "factory": pypyRPythonTestFactory,
                   "category": 'macos-arm64',
                   "locks": [Salsa_m1_lock.access('counting')],
                  },
                  {"name": AARCH64OWN,
                   "slavenames": ["aarch64"],
                   "builddir": AARCH64OWN,
                   "factory": pypyOwnTestFactoryAarch64,
                   "category": 'aarch64',
                   "locks": [AARCH64Lock.access('counting')],
                  },
                  {"name": LINUX64RPYTHON,
                   #"slavenames": ["bencher4", "speed-old"],
                   "slavenames": ["bencher4", "benchmarker64"],
                   "builddir": LINUX64RPYTHON,
                   "factory": pypyRPythonTestFactory,
                   "category": 'linux64',
                   "locks": [Bencher4Lock.access('counting')],
                  },
                  {"name": AARCH64RPYTHON,
                   "slavenames": ["aarch64"],
                   "builddir": AARCH64RPYTHON,
                   "factory": pypyRPythonTestFactoryAarch64,
                   "category": 'aarch64',
                   "locks": [AARCH64Lock.access('counting')],
                  },
                  # {"name": APPLVLLINUX32,
                  #  #"slavenames": ["allegro32"],
                  #  "slavenames": ["benchmarker32"],
                  #  "builddir": APPLVLLINUX32,
                  #  "factory": pypyTranslatedAppLevelTestFactory,
                  #  'category': 'linux32',
                  #  "locks": [BenchmarkerLock.access('counting')],
                  # },
                  # {"name": APPLVLLINUX64,
                  #  #"slavenames": ["bencher4", "speed-old"],
                  #  "slavenames": ["bencher4"],
                  #  "builddir": APPLVLLINUX64,
                  #  "factory": pypyTranslatedAppLevelTestFactory64,
                  #  "category": "linux64",
                  #  "locks": [Bencher4Lock.access('counting')],
                  # },
                  # {"name": LIBPYTHON_LINUX32,
                  #  "slavenames": ["bencher4_32"],
                  #  #"slavenames": ["allegro32"],
                  #  "builddir": LIBPYTHON_LINUX32,
                  #  "factory": pypyTranslatedLibPythonTestFactory,
                  #  'category': 'linux32',
                  #  "locks": [BenchmarkerLock.access('counting')],
                  # },
                  # {"name": LIBPYTHON_LINUX64,
                  #  #"slavenames": ["bencher4", "speed-old"],
                  #  "slavenames": ["bencher4"],
                  #  "builddir": LIBPYTHON_LINUX64,
                  #  "factory": pypyTranslatedLibPythonTestFactory,
                  #  "category": "linux64",
                  #  "locks": [Bencher4Lock.access('counting')],
                  # },
                  {"name" : JITLINUX32,
                   #"slavenames": ["allegro32"],
                   "slavenames": ["bencher4_32", "salsa_32", "benchmarker32", "benchmarker2-32"],
                   'builddir' : JITLINUX32,
                   'factory' : pypyJITTranslatedTestFactory,
                   'category' : 'linux32',
                   "locks": [BenchmarkerLock.access('counting'),
                             Benchmarker2Lock.access('counting')],
                   },
                  {'name': JITLINUX64,
                   #'slavenames': ["bencher4", "speed-old"],
                   'slavenames': ["bencher4", "benchmarker64"],
                   'builddir': JITLINUX64,
                   'factory': pypyJITTranslatedTestFactory64,
                   'category': 'linux64',
                   "locks": [Bencher4Lock.access('counting')],
                  },
                  {'name': JITAARCH64,
                   'slavenames': ["aarch64"],
                   'builddir': JITAARCH64,
                   'factory': pypyJITTranslatedTestFactoryAARCH64,
                   'category': 'aarch64',
                   "locks": [AARCH64Lock.access('counting')],
                  },
                  {"name": JITBENCH64_2,
                   "slavenames": ["benchmarker2"],
                   "builddir": JITBENCH64_2,
                   "factory": pypyJITBenchmark2Factory64,
                   "category": "benchmark-run",
                   # the locks are acquired with fine grain inside the build
                   },
                  {"name": CPYTHONBENCH64_2,
                   "slavenames": ["benchmarker2"],
                   "builddir": CPYTHONBENCH64_2,
                   "factory": cpythonBenchmark2Factory64,
                   "category": "benchmark-run",
                   # the locks are acquired with fine grain inside the build
                   },
                   {"name": JITBENCH64_NEW,
                    "slavenames": ['benchmarker'],
                    "builddir": JITBENCH64_NEW,
                    "factory": pypyJITBenchmarkFactory64_speed,
                    "category": "benchmark-run",
                    "locks": [BenchmarkerLock.access('exclusive')],
                    },
                  {"name" : JITMACOS64,
                   "slavenames": ["salsa-m1-x86_64"],
                   'builddir' : JITMACOS64,
                   'factory' : pypyJITTranslatedTestFactoryMACOS_X86_64,
                   'category' : 'macos-x86_64',
                   "locks": [Salsa_m1_lock.access('counting')],
                   },
                  {"name" : JITMACOSARM64,
                   "slavenames": ["salsa-m1-arm64", ],
                   'builddir' : JITMACOSARM64,
                   'factory' : pypyJITTranslatedTestFactoryMACOS_ARM64,
                   'category' : 'macos-arm64',
                   "locks": [Salsa_m1_lock.access('counting')],
                   },

                  # Windows
                 #  {"name": WIN32OWN,
                 #   "slavenames": ["SalsaSalsa"],
                 #   "builddir": WIN32OWN,
                 #   "factory": pypyOwnTestFactoryWin,
                 #   "locks": [WinSlaveLock.access('counting')],
                 #   "category": 'win32',
                 #  },
                 #  {"name": WIN32RPYTHON,
                 #   "slavenames": ["SalsaSalsa"],
                 #   "builddir": WIN32RPYTHON,
                 #   "factory": pypyRPythonTestFactoryWin,
                 #   "locks": [WinSlaveLock.access('counting')],
                 #   "category": 'win32',
                 #  },
                 # {"name": APPLVLWIN32,
                 #   "slavenames": ["SalsaSalsa", ],
                 #   "builddir": APPLVLWIN32,
                 #   "factory": pypyTranslatedAppLevelTestFactoryWin,
                 #   "locks": [WinSlaveLock.access('counting')],
                 #   "category": "win32",
                 #  },
                 #  {"name" : JITWIN32,
                 #   "slavenames": ["SalsaSalsa"],
                 #   'builddir' : JITWIN32,
                 #   'factory' : pypyJITTranslatedTestFactoryWin,
                 #   "locks": [WinSlaveLock.access('counting')],
                 #   'category' : 'win32',
                 #   },
                  {"name": WIN64OWN,
                   "slavenames": ["SalsaSalsa64"],
                   "builddir": WIN64OWN,
                   "factory": pypyOwnTestFactoryWin64,
                   "category": 'win64',
                   "locks": [WinSlaveLock.access('counting')],
                  },
                  {"name": WIN64RPYTHON,
                   "slavenames": ["SalsaSalsa64"],
                   "builddir": WIN64RPYTHON,
                   "factory": pypyRPythonTestFactoryWin64,
                   "category": 'win64',
                   "locks": [WinSlaveLock.access('counting')],
                  },
                  {"name" : JITWIN64,
                   "slavenames": ["SalsaSalsa64"],
                   'builddir' : JITWIN64,
                   'factory' : pypyJITTranslatedTestFactoryWin64,
                   'category' : 'win64',
                   "locks": [WinSlaveLock.access('counting')],
                   },

                 # PPC
                 #  {"name": JITONLYLINUXPPC64,
                 #   "slavenames": ['gcc1'],
                 #   "builddir": JITONLYLINUXPPC64,
                 #   "factory": pypyJitOnlyOwnTestFactory,
                 #   "category": 'linux-ppc64',
                 #   },
                  # {'name': NUMPY_64,
                  #  'slavenames': ["bencher4", "benchmarker64"],
                  #  'builddir': NUMPY_64,
                  #  'factory': pypyNumpyCompatability,
                  #  'category': 'numpy',
                  #  'locks': [BenchmarkerLock.access('counting')],
                  #  "locks": [Bencher4Lock.access('counting')],
                  # },
                  # {'name': NUMPY_WIN,
                  #  'slavenames': ["SalsaSalsa"],
                  #  'builddir': NUMPY_WIN,
                  #  'factory': pypyNumpyCompatabilityWin,
                  #  "locks": [WinSlaveLock.access('counting')],
                  #  'category': 'numpy',
                  # },
                  # {'name': PYPYBUILDBOT,
                  #  'slavenames': ['cobra'],
                  #  'builddir': PYPYBUILDBOT,
                  #  'factory': pypybuilds.PyPyBuildbotTestFactory(),
                  #  'category': 'buildbot',
                  #  "locks": [Bencher4Lock.access('counting')],
                  # },
                  # S390X
                  # {"name": LINUX_S390XOWN,
                  #  "slavenames": ["s390x-slave"],
                  #  "builddir": LINUX_S390XOWN,
                  #  "factory": pypyOwnTestFactory,
                  #  "category": 'linux-s390x',
                  # },
                  # {"name": LINUX_S390XRPYTHON,
                  #  "slavenames": ["s390x-slave"],
                  #  "builddir": LINUX_S390XRPYTHON,
                  #  "factory": pypyRPythonTestFactory,
                  #  "category": 'linux-s390x',
                  # },
                  # {'name': JITLINUX_S390X,
                  #  'slavenames': ['s390x-slave'],
                  #  'builddir': JITLINUX_S390X ,
                  #  'factory': pypyJITTranslatedTestFactoryS390X,
                  #  'category': 'linux-s390x',
                  # },
                ], # + ARM.builders,

    # http://readthedocs.org/docs/buildbot/en/latest/tour.html#debugging-with-manhole
    #'manhole': manhole.PasswordManhole("tcp:1234:interface=127.0.0.1",
    #                                    "buildmaster","XndZopHM"),
    'buildbotURL': 'http://buildbot.pypy.org/',  # with a trailing '/'!
    'projectURL': 'http://pypy.org/',
    'projectName': 'PyPy',
    'logMaxSize': 5*1024*1204, # 5M
    'revlink': revlink,
    }

if we_are_debugging():
    # A debugging master has every builder pointed at the local slave (see
    # master.cfg), so a Nightly firing would start the whole night's work
    # here.  Keep the force schedulers and the Triggerables the build steps
    # expect to find, drop the clocks.
    BuildmasterConfig['schedulers'] = [
        s for s in BuildmasterConfig['schedulers']
        if not isinstance(s, Nightly)]
