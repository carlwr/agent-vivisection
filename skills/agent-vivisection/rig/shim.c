/* Trace shim: runs a noninteractive CLI in its caller's place — its stdin
the caller's, its output streamed through — and records each invocation in
a trace dir, raw: lib/rawtrace.py's layout, for the host to assemble. Built
by rig.py (shim_flags): its defines come from rawtrace.

Rig mode (RIG_TURN defined): a copy per CLI is its PATH entry, the CLI's
name the copy's. The turn's config, RIG_TURN's lines `KEY VALUE`:
  real NAME PATH     CLI NAME's real binary (none: not found, 127)
  trace_dir PATH     the trace dir, made if missing — not its parent (none:
                     unrecorded)
  max_invocations N  budget per trace dir and CLI name; past it, exit 127,
                     recorded refused (default 0: none)
  unset NAME         NAME kept out of the CLI's env; a line each
The env reaches the CLI as is, VIVI_* too, but for `unset` names.

Env mode, elsewhere: built, or linked, under the CLI's name. The config by
env, VIVI_* reaching neither the CLI nor its children: VIVI_REAL_BIN,
VIVI_TRACE_DIR, VIVI_MAX_INVOCATIONS — and VIVI_NAME, the CLI's name
(default: the invoked one).

The CLI runs as its caller would run it — fds, env, exit status, death by a
signal, signals it ignores, blocks or has pending; its argv[0] its name —
but for:
- stdout and stderr: pipes, streamed through — one for both where the
  caller's reach one file, its order kept; a write error past the pipe
  (ENOSPC: a full disk, /dev/full; ECONNRESET: a socket's reader gone,
  bytes unread) is not the CLI's — its writes succeed, and once the shim's
  fail, its next ones get SIGPIPE
- signals sent to the shim: forwarded; sent to its process group, or by
  name or command line (killall, pkill -f: the shim's are the CLI's), they
  reach the CLI twice — a CLI that counts them (a second Ctrl-C: quit at
  once) counts two
- the shim killed by a signal it doesn't forward (SIGKILL): on Linux the
  CLI SIGKILLed with it, elsewhere left running; its end unrecorded —
  unfinished
- children it leaves holding stdout or stderr: passed through after its
  exit, unrecorded (handoff)
- a script: the kernel hands its interpreter the real path, its $0
- a signal in the shim's first microseconds, before its handlers: kills
  it before the CLI runs, untraced
- the env, in rig mode: `unset` (above)

Recording is best-effort: a trace dir it can't write leaves the CLI as it
would run, unrecorded — its budget unkept.
 */
#ifdef __APPLE__
#define _DARWIN_C_SOURCE
#else
#define _GNU_SOURCE
#endif

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/prctl.h>
#endif
#ifdef __APPLE__
#include <sys/sysctl.h>
#endif

extern char **environ;

/* --- contracts with the rest of the rig --- */

/* the config (the header above): env mode's env; rig mode's RIG_TURN keys,
 * as rig.py turn_config writes them */
#define ENV_PREFIX "VIVI_"
#define ENV_REAL ENV_PREFIX "REAL_BIN"
#define ENV_TRACE_DIR ENV_PREFIX "TRACE_DIR"
#define ENV_MAX ENV_PREFIX "MAX_INVOCATIONS"
#define ENV_NAME ENV_PREFIX "NAME"
#define TURN_REAL "real"
#define TURN_TRACE_DIR "trace_dir"
#define TURN_MAX "max_invocations"
#define TURN_UNSET "unset"

/* the raw record, as lib/rawtrace.py's doc lays it out — its file names
 * (RT_*) rig.py's defines: an invocation's dir, its start's and end's
 * lines; its streams' files, the record's keys (lib/tracelog.py STREAMS);
 * fd 0's kinds, in lib/tracelog.py StdinKind's order */
#define DIR_FORMAT "%.6f-%ld" /* TS-PID */
#define ASIDE "." /* a name's prefix while written: tracelog skips it */
#define START_FORMAT "ts %.6f\npid %ld\nppid %ld\nstdin_kind %s\n"
#define END_FORMAT "status %d\nts_end %.6f\n"
#define END_REFUSED "refused 1\n"
#define END_CUT "cut"
#define STREAM_OUT "stdout"
#define STREAM_ERR "stderr"
#define STREAM_MERGED "merged"
enum stdin_kind {
  CLOSED,
  TTY,
  NUL,
  CHARDEV,
  PIPE,
  SOCKET,
  REG,
  DIRECTORY,
  OTHER
};
static const char *const STDIN_KINDS[] = {
    [CLOSED] = "closed",   [TTY] = "tty",       [NUL] = "null",
    [CHARDEV] = "chardev", [PIPE] = "pipe",     [SOCKET] = "socket",
    [REG] = "file",        [DIRECTORY] = "dir", [OTHER] = "other"};

/* the caller told, as its shell would: the CLI not run; past the budget */
#define NOT_RUN_FORMAT "%s: %s\n"
#define REFUSAL_FORMAT "%s: " RT_EXHAUSTED "\n"

/* --- */

enum { NOT_FOUND = 127, CANNOT_RUN = 126 }; /* the shell's statuses */
enum { CHUNK = 1 << 16, HELD_MAX = 64 };
/* once the CLI exits, what its children write is recorded until they idle
 * this long, or this long in all */
enum { QUIET_MS = 100 };
static const double DRAIN_S = 2.0;

/* signals a caller may send the CLI, by the shim's PID: all but the
 * uncatchable, job control's, those the shim's own I/O and limits raise,
 * and faults — the shim's own would loop through a handler */
static const int UNFORWARDED[] = {
    SIGKILL, SIGSTOP, SIGTSTP, SIGTTIN, SIGTTOU, SIGCONT, SIGCHLD, SIGPIPE,
    SIGXFSZ, SIGXCPU, SIGSEGV, SIGBUS,  SIGFPE,  SIGILL,  SIGTRAP, SIGSYS};
static sigset_t forwarded, handled; /* handled: forwarded, SIGCHLD */
static struct sigaction forwarding;
static sigset_t caller_mask, caller_pending;
static bool caller_ignores[NSIG];

/* the CLI's PID: 0 before it runs, signals held meanwhile; -1 once reaped,
 * signals dropped — never sent to a PID reused */
static volatile sig_atomic_t cli_pid;
static volatile sig_atomic_t held[HELD_MAX], held_n;
static volatile sig_atomic_t self_w = -1; /* SIGCHLD's self-pipe */
static int self_r = -1;

static void *alloc(size_t n) {
  void *p = malloc(n);
  if (!p)
    abort();
  return p;
}

static char *join(const char *dir, const char *name) {
  size_t n = strlen(dir) + strlen(name) + 2;
  char *p = alloc(n);
  snprintf(p, n, "%s/%s", dir, name);
  return p;
}

static const char *base(const char *path) {
  const char *slash = strrchr(path, '/');
  return slash ? slash + 1 : path;
}

static double now(clockid_t clock) {
  struct timespec t;
  clock_gettime(clock, &t);
  return t.tv_sec + t.tv_nsec / 1e9;
}

static void dispose(int sig, void (*handler)(int)) {
  struct sigaction sa = {0};
  sa.sa_handler = handler;
  sigaction(sig, &sa, NULL);
}

static void block(const sigset_t *set, sigset_t *old) {
  sigprocmask(SIG_BLOCK, set, old);
}

static void restore(const sigset_t *old) {
  sigprocmask(SIG_SETMASK, old, NULL);
}

static int cloexec_pipe(int fds[2], bool nonblock) {
#ifdef __linux__
  return pipe2(fds, O_CLOEXEC | (nonblock ? O_NONBLOCK : 0));
#else
  if (pipe(fds) < 0)
    return -1;
  for (int i = 0; i < 2; i++) {
    fcntl(fds[i], F_SETFD, FD_CLOEXEC);
    if (nonblock)
      fcntl(fds[i], F_SETFL, O_NONBLOCK);
  }
  return 0;
#endif
}

/* Write all of data — to a non-blocking fd too, as it drains; false once
 * fd takes no more (no reader, a full disk). */
static bool emit(int fd, const char *data, size_t len) {
  while (len) {
    ssize_t n = write(fd, data, len);
    if (n >= 0) {
      data += n;
      len -= n;
    } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
      struct pollfd p = {fd, POLLOUT, 0};
      poll(&p, 1, -1);
    } else if (errno != EINTR) {
      return false;
    }
  }
  return true;
}

#if !defined(__APPLE__) || defined(RIG_TURN)
/* A file's first `limit` bytes, NUL-terminated; NULL if unreadable. */
static char *slurp(const char *path, size_t limit, size_t *len) {
  int fd = open(path, O_RDONLY | O_CLOEXEC);
  if (fd < 0)
    return NULL;
  char *data = alloc(limit + 1);
  size_t n = 0;
  while (n < limit) {
    ssize_t got = read(fd, data + n, limit - n);
    if (got < 0 && errno == EINTR)
      continue;
    if (got <= 0)
      break;
    n += got;
  }
  close(fd);
  data[n] = '\0';
  *len = n;
  return data;
}
#endif

/* --- signals --- */

static void on_forwarded(int sig) {
  int e = errno;
  if (cli_pid > 0) {
    kill(cli_pid, sig);
  } else if (cli_pid == 0 && held_n < HELD_MAX) {
    held[held_n] = sig;
    held_n = held_n + 1;
  }
  errno = e;
}

static void on_child(int sig) {
  (void)sig;
  int e = errno;
  char c = 0;
  if (self_w >= 0 && write(self_w, &c, 1) < 0) {
  }
  errno = e;
}

/* The caller's mask, pending signals, dispositions, taken; signals sent to
 * the shim caught from here on, held until the CLI runs. */
static void catch_signals(void) {
  sigprocmask(SIG_SETMASK, NULL, &caller_mask);
  sigpending(&caller_pending);
  sigset_t all;
  sigfillset(&all); /* glibc's leaves out its own real-time signals */
  sigemptyset(&forwarded);
  for (int sig = 1; sig < NSIG; sig++) {
    struct sigaction old;
    if (sigaction(sig, NULL, &old) == 0)
      caller_ignores[sig] = old.sa_handler == SIG_IGN;
    bool skip = sigismember(&all, sig) != 1;
    for (size_t i = 0; i < sizeof UNFORWARDED / sizeof *UNFORWARDED; i++)
      skip |= sig == UNFORWARDED[i];
    if (!skip)
      sigaddset(&forwarded, sig);
  }
  handled = forwarded;
  sigaddset(&handled, SIGCHLD);
  forwarding.sa_mask = handled;
  forwarding.sa_flags = SA_RESTART;
  forwarding.sa_handler = on_forwarded;
  for (int sig = 1; sig < NSIG; sig++)
    if (sigismember(&forwarded, sig) == 1 && sigaction(sig, &forwarding, NULL))
      sigdelset(&forwarded, sig);
  struct sigaction sa = forwarding;
  sa.sa_handler = on_child;
  sa.sa_flags = SA_RESTART | SA_NOCLDSTOP;
  sigaction(SIGCHLD, &sa, NULL);
  /* the shim's own writes: EPIPE, EFBIG */
  dispose(SIGPIPE, SIG_IGN);
  dispose(SIGXFSZ, SIG_IGN);
  /* in the shim only: one the caller blocks, sent to the shim, reaches
   * the CLI pending under the caller's mask; one pending already stays so,
   * for the CLI's (spawn) — SIGCHLD aside, the shim's to reap by */
  sigset_t unblock = handled;
  for (int sig = 1; sig < NSIG; sig++)
    if (sig != SIGCHLD && sigismember(&caller_pending, sig) == 1)
      sigdelset(&unblock, sig);
  sigprocmask(SIG_UNBLOCK, &unblock, NULL);
}

/* The dispositions the shim changed, the caller's again. */
static void caller_dispositions(void) {
  for (int sig = 1; sig < NSIG; sig++)
    if (sigismember(&forwarded, sig) == 1 || sig == SIGCHLD || sig == SIGPIPE
        || sig == SIGXFSZ)
      dispose(sig, caller_ignores[sig] ? SIG_IGN : SIG_DFL);
}

/* The CLI runs: the signals held, sent on; from here on, at once. The
 * caller's pending, the CLI's now: the shim's dropped — ignoring one drops
 * it — later ones forwarded. */
static void forward(pid_t pid) {
  sigset_t old;
  block(&forwarded, &old);
  cli_pid = pid;
  for (int i = 0; i < held_n; i++)
    kill(pid, held[i]);
  held_n = 0;
  for (int sig = 1; sig < NSIG; sig++) {
    if (sigismember(&caller_pending, sig) == 1
        && sigismember(&forwarded, sig) == 1) {
      dispose(sig, SIG_IGN);
      sigaction(sig, &forwarding, NULL);
      sigdelset(&old, sig);
    }
  }
  restore(&old);
}

/* Not run: the shim ends as a CLI would that got the signals held — or,
 * those its caller ignores or blocks, does nothing yet. */
static void unhold(void) {
  caller_dispositions();
  restore(&caller_mask);
  for (int i = 0; i < held_n; i++)
    kill(getpid(), held[i]);
  held_n = 0;
}

/* The CLI's death by a signal, as its caller would see it — bash's
 * report, a pipeline's status — without a core dump of the shim's. */
static void die_by(int sig) {
  struct rlimit none = {0, 0};
  setrlimit(RLIMIT_CORE, &none);
  dispose(sig, SIG_DFL);
  sigset_t one;
  sigemptyset(&one);
  sigaddset(&one, sig);
  sigprocmask(SIG_UNBLOCK, &one, NULL);
  kill(getpid(), sig);
  exit(128 + sig); /* a signal not fatal by default */
}

/* --- the record --- */

/* fd 0's kind (lib/tracelog.py StdinKind), by fstat — never a read: the
 * CLI's to read; a file's or directory's path, best-effort. */
static enum stdin_kind stdin_of(char **path) {
  struct stat st, null;
  *path = NULL;
  if (fstat(0, &st) < 0)
    return CLOSED;
  enum stdin_kind kind = S_ISFIFO(st.st_mode)   ? PIPE
                         : S_ISSOCK(st.st_mode) ? SOCKET
                         : S_ISREG(st.st_mode)  ? REG
                         : S_ISDIR(st.st_mode)  ? DIRECTORY
                         : S_ISCHR(st.st_mode)  ? CHARDEV
                                                : OTHER;
  if (S_ISCHR(st.st_mode)) {
    if (isatty(0))
      kind = TTY;
    else if (stat("/dev/null", &null) == 0 && st.st_rdev == null.st_rdev)
      kind = NUL;
  }
  if (S_ISREG(st.st_mode) || S_ISDIR(st.st_mode)) {
    char *p = alloc(PATH_MAX + 1);
#ifdef __APPLE__
    bool found = fcntl(0, F_GETPATH, p) != -1;
#else
    ssize_t n = readlink("/proc/self/fd/0", p, PATH_MAX);
    bool found = n >= 0;
    if (found)
      p[n] = '\0';
#endif
    if (found)
      *path = p;
    else
      free(p);
  }
  return kind;
}

/* The caller's command line, each arg NUL-terminated; "" if unknown. */
static char *parent_cmd(pid_t ppid, size_t *len) {
#ifdef __APPLE__
  /* KERN_PROCARGS2: argc, the exec path, NULs, then argv's strings */
  int argmax, mib[3] = {CTL_KERN, KERN_ARGMAX, 0};
  size_t size = sizeof argmax;
  *len = 0;
  if (sysctl(mib, 2, &argmax, &size, NULL, 0) < 0)
    return alloc(1);
  char *buf = alloc(argmax);
  mib[1] = KERN_PROCARGS2;
  mib[2] = ppid;
  size = argmax;
  int argc;
  if (sysctl(mib, 3, buf, &size, NULL, 0) < 0 || size < sizeof argc)
    return buf;
  memcpy(&argc, buf, sizeof argc);
  char *p = buf + sizeof argc, *end = buf + size;
  while (p < end && *p)
    p++;
  while (p < end && !*p)
    p++;
  char *args = p;
  for (int i = 0; i < argc && p < end; i++)
    p += strnlen(p, end - p) + 1;
  *len = (p < end ? p : end) - args;
  memmove(buf, args, *len);
  return buf;
#else
  char path[48];
  snprintf(path, sizeof path, "/proc/%ld/cmdline", (long)ppid);
  char *cmd = slurp(path, 1 << 20, len);
  if (!cmd) {
    *len = 0;
    cmd = alloc(1);
  }
  return cmd;
#endif
}

/* A stream's bytes for the record, up to RT_KEEP: appended to its file as
 * they pass. A write that fails ends it, the rest cut. */
struct kept {
  const char *stream;
  int fd;
  size_t n;
  bool cut;
};

static void keep(struct kept *k, const char *data, size_t len) {
  size_t room = k->n < RT_KEEP ? RT_KEEP - k->n : 0;
  if (len > room) {
    k->cut = true;
    len = room;
  }
  while (len && k->fd >= 0) {
    ssize_t n = write(k->fd, data, len);
    if (n < 0 && errno == EINTR)
      continue;
    if (n < 0) {
      k->cut = true;
      close(k->fd);
      k->fd = -1;
    } else {
      k->n += n;
      data += n;
      len -= n;
    }
  }
}

/* The invocation's raw record in the trace dir (rawtrace's layout). Its
 * start's files are taken first: by the CLI's exit, its caller may be gone,
 * its cwd too. */
struct record {
  const char *trace_dir; /* NULL: unrecorded */
  char key[64];
  char *dir; /* once started */
  char *start, *argv, *cwd, *parent, *stdin_path;
  size_t argv_n, parent_n;
  struct kept kept[2];
  int streams;
};

static void record_init(struct record *r, const char *trace_dir, char **argv,
                        enum stdin_kind kind, char *stdin_path) {
  memset(r, 0, sizeof *r);
  r->trace_dir = trace_dir;
  double ts = now(CLOCK_REALTIME);
  snprintf(r->key, sizeof r->key, DIR_FORMAT, ts, (long)getpid());
  pid_t ppid = getppid();
  size_t n = 128 + strlen(STDIN_KINDS[kind]);
  r->start = alloc(n);
  snprintf(r->start, n, START_FORMAT, ts, (long)getpid(), (long)ppid,
           STDIN_KINDS[kind]);
  for (char **a = argv; *a; a++)
    r->argv_n += strlen(*a) + 1;
  r->argv = alloc(r->argv_n + 1);
  char *p = r->argv;
  for (char **a = argv; *a; a++)
    p = stpcpy(p, *a) + 1;
  r->cwd = getcwd(NULL, 0);
  if (!r->cwd) /* removed while in it */
    r->cwd = strdup(getenv("PWD") ? getenv("PWD") : "");
  r->parent = parent_cmd(ppid, &r->parent_n);
  r->stdin_path = stdin_path;
  if (trace_dir)
    mkdir(trace_dir, 0777); /* made already — or not to be: unrecorded */
}

static bool put(const char *dir, const char *name, const char *data,
                size_t len) {
  char *path = join(dir, name);
  int fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
  free(path);
  if (fd < 0)
    return false;
  bool whole = emit(fd, data, len);
  close(fd);
  return whole;
}

/* Its start, in place at once — written aside, renamed in — its streams'
 * files empty: the shape; each stream's kept. */
static void record_start(struct record *r, const char *const *streams, int n) {
  r->streams = n;
  for (int i = 0; i < n; i++)
    r->kept[i] = (struct kept){streams[i], -1, 0, false};
  if (!r->trace_dir)
    return;
  char aside_key[sizeof r->key + 1] = ASIDE;
  strcat(aside_key, r->key);
  char *aside = join(r->trace_dir, aside_key);
  char *final = join(r->trace_dir, r->key);
  bool ok =
      mkdir(aside, 0777) == 0
      && put(aside, RT_START, r->start, strlen(r->start))
      && put(aside, RT_ARGV, r->argv, r->argv_n)
      && put(aside, RT_CWD, r->cwd, strlen(r->cwd))
      && put(aside, RT_PARENT_CMD, r->parent, r->parent_n)
      && (!r->stdin_path
          || put(aside, RT_STDIN_PATH, r->stdin_path, strlen(r->stdin_path)));
  for (int i = 0; ok && i < n; i++)
    ok = put(aside, streams[i], "", 0);
  ok = ok && rename(aside, final) == 0;
  free(aside);
  if (!ok) {
    free(final);
    return;
  }
  r->dir = final;
  for (int i = 0; i < n; i++) {
    char *path = join(final, streams[i]);
    r->kept[i].fd = open(path, O_WRONLY | O_APPEND | O_CLOEXEC);
    r->kept[i].cut = r->kept[i].fd < 0;
    free(path);
  }
}

/* Its end, written aside, renamed in last: the record whole. status:
 * negative, killed by that signal. */
static void record_end(struct record *r, int status, double ended,
                       bool refused) {
  if (!r->dir)
    return;
  char end[256];
  int n = snprintf(end, sizeof end, END_FORMAT, status, ended);
  if (refused)
    n += snprintf(end + n, sizeof end - n, END_REFUSED);
  bool cut = false;
  for (int i = 0; i < r->streams; i++) {
    if (r->kept[i].cut) {
      n += snprintf(end + n, sizeof end - n, cut ? " %s" : END_CUT " %s",
                    r->kept[i].stream);
      cut = true;
    }
  }
  if (cut)
    n += snprintf(end + n, sizeof end - n, "\n");
  char *aside = join(r->dir, ASIDE RT_END), *final = join(r->dir, RT_END);
  if (put(r->dir, ASIDE RT_END, end, n))
    rename(aside, final);
  free(aside);
  free(final);
}

/* Spend one of `cap` invocations (0: unlimited); false once spent. The
 * count is a file, a byte per invocation, its writer holding a lock:
 * concurrent calls never overspend; one that can't be written, none. */
static bool reserve(const char *trace_dir, const char *name, long cap) {
  if (cap <= 0)
    return true;
  char *file = alloc(strlen(name) + sizeof RT_COUNT);
  strcpy(stpcpy(file, name), RT_COUNT);
  char *count = join(trace_dir, file);
  free(file);
  int fd = open(count, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0666);
  free(count);
  if (fd < 0)
    return true;
  while (flock(fd, LOCK_EX) < 0 && errno == EINTR)
    ;
  bool left = lseek(fd, 0, SEEK_END) < cap;
  if (left)
    emit(fd, ".", 1);
  close(fd);
  return left;
}

/* --- stdout, stderr --- */

/* The CLI's stdout or stderr: a pipe, streamed to the shim's own fd and
 * kept for the record. */
struct output {
  int fd; /* the shim's: the stream's destination */
  int r, w;
  struct kept *kept; /* NULL: unrecorded */
  bool open;
};

/* The CLI's stdout and stderr, a pipe each; one for both when the caller's
 * reach one file — 2>&1, one tty: their writes keep the order the caller
 * would see, recorded as one stream (merged). A pipe not made: the
 * caller's fd, unrecorded. */
struct outputs {
  struct output o[2];
  struct output *by_fd[3];
  const char *streams[2];
  int n, streams_n, err; /* err: stderr's stream */
};

static bool output(struct output *o, int fd) {
  int p[2];
  if (cloexec_pipe(p, false) < 0)
    return false;
  *o = (struct output){fd, p[0], p[1], NULL, true};
  return true;
}

/* Whether fds a and b reach one file — a pipe, tty, socket. Not whether
 * they share an open file description (kcmp(2): seccomp denies it). */
static bool one_file(int a, int b) {
  struct stat sa, sb;
  return fstat(a, &sa) == 0 && fstat(b, &sb) == 0 && sa.st_dev == sb.st_dev
         && sa.st_ino == sb.st_ino;
}

static void outputs_init(struct outputs *os, const bool shut[3]) {
  memset(os, 0, sizeof *os);
  if (!shut[1] && !shut[2] && one_file(1, 2)) {
    os->streams[0] = STREAM_MERGED;
    os->streams_n = 1;
    if (output(&os->o[0], 1)) {
      os->by_fd[1] = os->by_fd[2] = &os->o[0];
      os->n = 1;
    }
    return;
  }
  os->streams[0] = STREAM_OUT;
  os->streams[1] = STREAM_ERR;
  os->streams_n = 2;
  os->err = 1;
  for (int fd = 1; fd <= 2; fd++)
    if (!shut[fd] && output(&os->o[os->n], fd))
      os->by_fd[fd] = &os->o[os->n++];
}

static void output_close(struct output *o) {
  if (o->open) {
    close(o->r);
    o->open = false;
  }
}

static char chunk[CHUNK];

/* A chunk through. At EOF, or once the shim's fd takes no more: closed —
 * the CLI's next write gets SIGPIPE, as a CLI under `| head -1`. */
static void pump(struct output *o) {
  ssize_t n;
  while ((n = read(o->r, chunk, sizeof chunk)) < 0 && errno == EINTR)
    ;
  if (n > 0 && o->kept)
    keep(o->kept, chunk, n);
  if (n <= 0 || !emit(o->fd, chunk, n))
    output_close(o);
}

static bool any_open(const struct outputs *os) {
  for (int i = 0; i < os->n; i++)
    if (os->o[i].open)
      return true;
  return false;
}

static void drain_self(void) {
  char buf[64];
  while (read(self_r, buf, sizeof buf) > 0)
    ;
}

/* poll(2) over the open outputs, and `also` if not -1: the ready pumped.
 * poll's result. */
static int wait_outputs(struct outputs *os, int also, int timeout_ms) {
  struct pollfd p[3];
  struct output *of[3];
  int n = 0;
  for (int i = 0; i < os->n; i++) {
    if (os->o[i].open) {
      p[n] = (struct pollfd){os->o[i].r, POLLIN, 0};
      of[n++] = &os->o[i];
    }
  }
  if (also >= 0) {
    p[n] = (struct pollfd){also, POLLIN, 0};
    of[n++] = NULL;
  }
  int ready = poll(p, n, timeout_ms);
  for (int i = 0; ready > 0 && i < n; i++) {
    if (!p[i].revents)
      continue;
    if (of[i])
      pump(of[i]);
    else
      drain_self();
  }
  return ready;
}

/* The forwarder holds nothing else: another fd held open would keep its
 * pipe from EOF, a reader's or a writer's. */
static void close_others(const int *spare, int n) {
  DIR *d = opendir("/dev/fd");
  int max = 0, *fds = NULL;
  if (d) {
    int cap = 0;
    for (struct dirent *e; (e = readdir(d));) {
      if (e->d_name[0] == '.')
        continue;
      if (max == cap)
        fds = realloc(fds, (cap = 2 * cap + 16) * sizeof *fds);
      if (!fds)
        abort();
      fds[max++] = atoi(e->d_name);
    }
    closedir(d);
  } else {
    max = 1024;
  }
  for (int i = 0; i < max; i++) {
    int fd = fds ? fds[i] : i;
    bool spared = false;
    for (int j = 0; j < n; j++)
      spared |= fd == spare[j];
    if (!spared)
      close(fd);
  }
  free(fds);
}

/* Outputs open past the CLI's exit — children it left hold them: a forked
 * forwarder passes them through to EOF, so the shim exits as the CLI did;
 * unrecorded. */
static void handoff(struct outputs *os) {
  if (!any_open(os))
    return;
  if (fork() != 0) {
    for (int i = 0; i < os->n; i++)
      output_close(&os->o[i]);
    return;
  }
  /* signals to the shim's group, ignored: the children whose output it
   * passes may outlive them */
  for (int sig = 1; sig < NSIG; sig++)
    if (sigismember(&forwarded, sig) == 1)
      dispose(sig, SIG_IGN);
  dispose(SIGCHLD, SIG_DFL);
  self_w = -1;
  int spare[4], n = 0;
  for (int i = 0; i < os->n; i++) {
    if (os->o[i].open) {
      os->o[i].kept = NULL;
      spare[n++] = os->o[i].r;
      spare[n++] = os->o[i].fd;
    }
  }
  close_others(spare, n);
  while (any_open(os))
    wait_outputs(os, -1, -1);
  _exit(0);
}

/* --- the CLI --- */

/* The CLI's process, its PID: forked, signals blocked meanwhile — none
 * handled in it by the shim's handlers — its stdout and stderr dup'd in,
 * the caller's dispositions, pending signals and mask back, real exec'd.
 * -1: not run, *err exec's errno. */
static pid_t spawn(const char *real, char **argv, char **envp, const int out[3],
                   int *err) {
  int ep[2]; /* close-on-exec: EOF once exec'd; else exec's errno */
  if (cloexec_pipe(ep, false) < 0) {
    *err = errno;
    return -1;
  }
  sigset_t all, old;
  sigfillset(&all);
  block(&all, &old);
  pid_t shim = getpid(), pid = fork();
  if (pid == 0) {
    for (int fd = 1; fd <= 2; fd++)
      if (out[fd] >= 0)
        dup2(out[fd], fd);
    caller_dispositions();
    /* fork left the CLI none pending: the caller's again */
    for (int sig = 1; sig < NSIG; sig++)
      if (sigismember(&caller_pending, sig) == 1)
        kill(getpid(), sig);
#ifdef __linux__
    /* the CLI's death with the shim's, by SIGKILL too */
    prctl(PR_SET_PDEATHSIG, (unsigned long)SIGKILL);
    if (getppid() != shim)
      kill(getpid(), SIGKILL);
#else
    (void)shim;
#endif
    restore(&caller_mask);
    execve(real, argv, envp);
    int e = errno;
    if (write(ep[1], &e, sizeof e) < 0) {
    }
    _exit(CANNOT_RUN);
  }
  int fork_err = errno;
  restore(&old);
  close(ep[1]);
  if (pid < 0) {
    close(ep[0]);
    *err = fork_err;
    return -1;
  }
  int e;
  ssize_t n;
  while ((n = read(ep[0], &e, sizeof e)) < 0 && errno == EINTR)
    ;
  close(ep[0]);
  if (n != (ssize_t)sizeof e)
    return pid;
  while (waitpid(pid, NULL, 0) < 0 && errno == EINTR)
    ;
  *err = e;
  return -1;
}

/* Whether the CLI exited, *status its status — negative: killed by that
 * signal. */
static bool reaped(pid_t pid, int *status) {
  sigset_t old;
  block(&forwarded, &old);
  int ws;
  pid_t got;
  while ((got = waitpid(pid, &ws, WNOHANG)) < 0 && errno == EINTR)
    ;
  if (got == pid)
    *status = WIFSIGNALED(ws) ? -WTERMSIG(ws) : WEXITSTATUS(ws);
  else if (got < 0) /* not ours to wait for: never, but no spin */
    *status = CANNOT_RUN;
  if (got != 0)
    cli_pid = -1;
  restore(&old);
  return got != 0;
}

struct config {
  const char *name, *real, *trace_dir;
  long cap;
  char **envp;
};

/* environ, without the entries `drop` picks */
static char **env_without(bool (*drop)(const char *entry, const void *arg),
                          const void *arg) {
  size_t n = 0;
  for (char **e = environ; *e; e++)
    n++;
  char **envp = alloc((n + 1) * sizeof *envp);
  n = 0;
  for (char **e = environ; *e; e++)
    if (!drop(*e, arg))
      envp[n++] = *e;
  envp[n] = NULL;
  return envp;
}

#ifdef RIG_TURN
/* an entry of one of `names`, a NULL-terminated array */
static bool named(const char *entry, const void *names) {
  for (const char *const *n = names; *n; n++) {
    size_t len = strlen(*n);
    if (!strncmp(entry, *n, len) && (entry[len] == '=' || !entry[len]))
      return true;
  }
  return false;
}
#else
static bool configuring(const char *entry, const void *unused) {
  (void)unused;
  return !strncmp(entry, ENV_PREFIX, sizeof ENV_PREFIX - 1);
}
#endif

/* After the CLI's exit: what its children write, until they idle, then
 * handed off. */
static void drain(struct outputs *os) {
  double end = now(CLOCK_MONOTONIC) + DRAIN_S;
  while (any_open(os) && now(CLOCK_MONOTONIC) < end) {
    int ready = wait_outputs(os, -1, QUIET_MS);
    if (ready == 0 || (ready < 0 && errno != EINTR))
      break;
  }
  handoff(os);
}

/* Run the CLI, its output streamed through until it exits, recorded from
 * just before its start; one that can't start: as its shell would say.
 * `shut`: std fds closed — the CLI's too. Its status; *ended, as it
 * exited. */
static int run(const struct config *c, char **argv, const bool shut[3],
               struct record *r, double *ended) {
  struct outputs os;
  outputs_init(&os, shut);
  record_start(r, os.streams, os.streams_n);
  for (int i = 0; i < os.n; i++)
    os.o[i].kept = &r->kept[os.o[i].fd == 1 ? 0 : os.err];
  int out[3] = {-1, -1, -1}, err = ENOENT;
  for (int fd = 1; fd <= 2; fd++)
    if (os.by_fd[fd])
      out[fd] = os.by_fd[fd]->w;
  pid_t pid = c->real ? spawn(c->real, argv, c->envp, out, &err) : -1;
  for (int i = 0; i < os.n; i++)
    close(os.o[i].w); /* the CLI's: EOF once it lets go */
  if (pid < 0) {
    unhold();
    char msg[512];
    int n = snprintf(msg, sizeof msg, NOT_RUN_FORMAT, c->name, strerror(err));
    n = n < (int)sizeof msg ? n : (int)sizeof msg - 1;
    emit(2, msg, n);
    keep(&r->kept[os.err], msg, n);
    *ended = now(CLOCK_REALTIME);
    return err == ENOENT ? NOT_FOUND : CANNOT_RUN;
  }
  forward(pid);
  int status = 0;
  while (!reaped(pid, &status))
    wait_outputs(&os, self_r, self_r >= 0 ? -1 : 10);
  *ended = now(CLOCK_REALTIME);
  drain(&os);
  return status;
}

static struct config configure(int argc, char **argv) {
  struct config c = {0};
  const char *invoked = argc > 0 ? argv[0] : "";
#ifdef RIG_TURN
  static char exe[PATH_MAX + 1];
  ssize_t n = readlink("/proc/self/exe", exe, PATH_MAX);
  if (n >= 0) {
    exe[n] = '\0';
    invoked = exe;
  }
  c.name = base(invoked);
  size_t len = 0;
  char *turn = slurp(RIG_TURN, 1 << 20, &len), *save = NULL;
  size_t lines = 1, unset_n = 0;
  for (size_t i = 0; i < len; i++)
    lines += turn[i] == '\n';
  const char **unset = alloc((lines + 1) * sizeof *unset);
  for (char *line = turn ? strtok_r(turn, "\n", &save) : NULL; line;
       line = strtok_r(NULL, "\n", &save)) {
    char *value = strchr(line, ' ');
    if (!value)
      continue;
    *value++ = '\0';
    if (!strcmp(line, TURN_TRACE_DIR)) {
      c.trace_dir = value;
    } else if (!strcmp(line, TURN_MAX)) {
      c.cap = strtol(value, NULL, 10);
    } else if (!strcmp(line, TURN_REAL)) {
      char *path = strchr(value, ' ');
      if (!path)
        continue;
      *path++ = '\0';
      if (!strcmp(value, c.name))
        c.real = path;
    } else if (!strcmp(line, TURN_UNSET) && *value) {
      unset[unset_n++] = value;
    }
  }
  unset[unset_n] = NULL;
  c.envp = env_without(named, unset);
#else
  const char *named = getenv(ENV_NAME);
  c.name = named && *named ? named : base(invoked);
  c.real = getenv(ENV_REAL);
  c.trace_dir = getenv(ENV_TRACE_DIR);
  const char *cap = getenv(ENV_MAX);
  c.cap = cap ? strtol(cap, NULL, 10) : 0;
  c.envp = env_without(configuring, NULL);
#endif
  if (c.trace_dir && !*c.trace_dir)
    c.trace_dir = NULL;
  return c;
}

int main(int argc, char **argv) {
  catch_signals();
  char *stdin_path;
  enum stdin_kind kind = stdin_of(&stdin_path);
  /* closed std fds held by close-on-exec placeholders: the shim's own fds
   * can't land there, and the CLI still finds them closed */
  bool shut[3];
  for (int fd = 0; fd < 3; fd++)
    shut[fd] = fcntl(fd, F_GETFD) < 0;
  for (int fd = 0; fd < 3; fd++)
    if (shut[fd]) /* an open takes the lowest free fd: a shut one */
      open("/dev/null", O_RDWR | O_CLOEXEC);
  int sp[2];
  if (cloexec_pipe(sp, true) == 0) {
    self_r = sp[0];
    self_w = sp[1];
  }

  struct config c = configure(argc, argv);
  char **cli_argv = alloc((argc + 2) * sizeof *cli_argv);
  cli_argv[0] = (char *)c.name;
  for (int i = 1; i < argc; i++)
    cli_argv[i] = argv[i];
  cli_argv[argc > 0 ? argc : 1] = NULL;
  struct record r;
  record_init(&r, c.trace_dir, cli_argv, kind, stdin_path);

  int status;
  double ended;
  bool refused = c.trace_dir && !reserve(c.trace_dir, c.name, c.cap);
  if (refused) {
    char msg[512];
    int n = snprintf(msg, sizeof msg, REFUSAL_FORMAT, c.name, c.cap, c.cap);
    n = n < (int)sizeof msg ? n : (int)sizeof msg - 1;
    emit(2, msg, n);
    const char *const streams[] = {STREAM_OUT, STREAM_ERR};
    record_start(&r, streams, 2);
    keep(&r.kept[1], msg, n);
    unhold();
    status = NOT_FOUND;
    ended = now(CLOCK_REALTIME);
  } else {
    status = run(&c, cli_argv, shut, &r, &ended);
  }
  record_end(&r, status, ended, refused);
  if (status < 0)
    die_by(-status);
  return status;
}
