/*
 * relay: the only way out of repo-guard's sandbox.
 *
 * A sandbox container has no network. This program listens on 127.0.0.1:<port> inside
 * it and passes every connection to a Unix socket that the runner mounts into the
 * container. Behind that socket is the runner's proxy, which decides what may pass.
 *
 * usage: relay [--background] <unix-socket> <port>
 *
 * It runs as the first process of the container and never exits by itself. With
 * --background it returns once the port is open and goes on in a process of its own,
 * so that a program started after it never finds the port closed.
 * Build: cc -static -O2 -Wall -Wextra -o relay relay.c
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static int write_all(int fd, const char *data, ssize_t length) {
  while (length > 0) {
    ssize_t written = write(fd, data, (size_t)length);
    if (written < 0) {
      if (errno == EINTR) continue;
      return -1;
    }
    data += written;
    length -= written;
  }
  return 0;
}

/* Copies both ways until both sides have closed. */
static void pump(int client, int upstream) {
  struct pollfd fds[2] = {{client, POLLIN, 0}, {upstream, POLLIN, 0}};
  int peer[2] = {upstream, client};
  char buffer[65536];
  int open_sides = 2;
  while (open_sides > 0) {
    if (poll(fds, 2, -1) < 0) {
      if (errno == EINTR) continue;
      return;
    }
    for (int i = 0; i < 2; i++) {
      if (fds[i].fd < 0 || !(fds[i].revents & (POLLIN | POLLHUP | POLLERR))) continue;
      ssize_t count = read(fds[i].fd, buffer, sizeof buffer);
      if (count > 0 && write_all(peer[i], buffer, count) == 0) continue;
      shutdown(peer[i], SHUT_WR);
      fds[i].fd = -1;
      open_sides--;
    }
  }
}

static int connect_upstream(const char *path) {
  struct sockaddr_un address = {.sun_family = AF_UNIX};
  if (strlen(path) >= sizeof address.sun_path) return -1;
  snprintf(address.sun_path, sizeof address.sun_path, "%s", path);
  int fd = socket(AF_UNIX, SOCK_STREAM, 0);
  if (fd < 0) return -1;
  if (connect(fd, (struct sockaddr *)&address, sizeof address) < 0) {
    close(fd);
    return -1;
  }
  return fd;
}

int main(int argc, char **argv) {
  int background = argc > 1 && strcmp(argv[1], "--background") == 0;
  if (background) {
    argc--;
    argv++;
  }
  if (argc != 3) {
    fprintf(stderr, "usage: relay [--background] <unix-socket> <port>\n");
    return 2;
  }
  int port = atoi(argv[2]);
  if (port <= 0 || port > 65535) {
    fprintf(stderr, "relay: bad port %s\n", argv[2]);
    return 2;
  }
  signal(SIGCHLD, SIG_IGN); /* children are reaped by the kernel */
  signal(SIGPIPE, SIG_IGN);

  int listener = socket(AF_INET, SOCK_STREAM, 0);
  int one = 1;
  struct sockaddr_in address = {.sin_family = AF_INET, .sin_port = htons((uint16_t)port)};
  address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  if (listener < 0 || setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one) < 0 ||
      bind(listener, (struct sockaddr *)&address, sizeof address) < 0 || listen(listener, 64) < 0) {
    perror("relay: listen");
    return 1;
  }
  if (background) {
    pid_t server = fork();
    if (server < 0) {
      perror("relay: fork");
      return 1;
    }
    if (server > 0) return 0;
    /* Whoever reads the program's output must not wait for the relay to close it. */
    int nothing = open("/dev/null", O_RDWR);
    if (nothing >= 0) {
      dup2(nothing, STDIN_FILENO);
      dup2(nothing, STDOUT_FILENO);
      dup2(nothing, STDERR_FILENO);
    }
  }
  for (;;) {
    int client = accept(listener, NULL, NULL);
    if (client < 0) {
      if (errno == EINTR) continue;
      perror("relay: accept");
      return 1;
    }
    pid_t child = fork();
    if (child == 0) {
      close(listener);
      int upstream = connect_upstream(argv[1]);
      if (upstream < 0) _exit(1); /* the proxy is closed: the connection just ends */
      pump(client, upstream);
      _exit(0);
    }
    close(client);
  }
}
