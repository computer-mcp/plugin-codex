import Darwin
import Foundation
import Testing

@testable import CodexAdapter

@Suite(.serialized)
struct CodexAppServerProcessTransportTests {
  @Test(.timeLimit(.minutes(1)))
  func supervisorExitDoesNotProveChildGroupCleanup() async throws {
    let workspace = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: workspace) }
    let hold = workspace.appendingPathComponent("hold")
    try Data().write(to: hold)
    let transport = try ManagedLineProcess(
      configuration: .init(
        executable: "/usr/bin/python3",
        arguments: [
          "-c",
          """
          import os, time
          print(os.getpid(), flush=True)
          os.close(1)
          os.close(2)
          while os.path.exists("hold"):
              time.sleep(0.01)
          """,
        ],
        workingDirectory: workspace,
        terminationGraceMilliseconds: 10, killGraceMilliseconds: 100))
    var lines = transport.inboundLines.makeAsyncIterator()
    let ready = try #require(try await lines.next())
    let child = try #require(Int32(ready))
    let running = await transport.snapshot()
    let supervisor = try #require(running.supervisorProcessID)
    #expect(Darwin.kill(supervisor, SIGKILL) == 0)
    let deadline = ContinuousClock.now + .seconds(2)
    while !(await transport.snapshot().hasExited), ContinuousClock.now < deadline {
      try await Task.sleep(for: .milliseconds(10))
    }
    let orphaned = await transport.snapshot()
    #expect(orphaned.hasExited)
    #expect(orphaned.cleanupConfirmed == false)
    #expect(orphaned.state == .failed)
    await transport.close()
    #expect(Darwin.kill(child, 0) == 0)
    #expect(await transport.snapshot().cleanupConfirmed == false)
    try FileManager.default.removeItem(at: hold)
    let cleanupDeadline = ContinuousClock.now + .seconds(4)
    while await transport.snapshot().cleanupConfirmed != true, ContinuousClock.now < cleanupDeadline
    {
      try await Task.sleep(for: .milliseconds(10))
    }
    #expect(await transport.snapshot().cleanupConfirmed == true)
  }

  @Test
  func oversizedTrailingFrameFailsAfterAValidLine() async throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let response = directory.appendingPathComponent("response")
    try Data(("ok\n" + String(repeating: "x", count: 100)).utf8).write(to: response)
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/bin/cat", arguments: [response.path], workingDirectory: directory,
        maximumMessageBytes: 16))
    var lines = transport.inboundLines.makeAsyncIterator()
    do {
      #expect(try await lines.next() == "ok")
      _ = try await lines.next()
      Issue.record("Expected oversized trailing frame to fail")
    } catch {
      if case ManagedLineProcessError.oversizedMessage(let limit) = error {
        #expect(limit == 16)
      } else {
        Issue.record("Expected a bounded frame error, received \(error)")
      }
    }
    await transport.close()
  }

  @Test
  func hostDeathReapsResponsiveCommandAndLongDeadlineTimer() async throws {
    let owner = Process()
    owner.executableURL = URL(fileURLWithPath: "/bin/sleep")
    owner.arguments = ["30"]
    try owner.run()
    defer { if owner.isRunning { owner.terminate() } }
    let transport = try ManagedLineProcess(
      configuration: .init(
        executable: "/usr/bin/python3",
        arguments: [
          "-c",
          "import os,signal,time; signal.signal(signal.SIGTERM,lambda *_:exit(0)); print(os.getpid(),flush=True); time.sleep(30)",
        ],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 30_000, ownerProcessID: owner.processIdentifier))
    do {
      var lines = transport.inboundLines.makeAsyncIterator()
      let ready = try #require(try await lines.next())
      let child = try #require(Int32(ready))
      owner.terminate()
      let deadline = ContinuousClock.now + .seconds(5)
      while !(await transport.snapshot().hasExited), ContinuousClock.now < deadline {
        try await Task.sleep(for: .milliseconds(10))
      }
      let stopped = await transport.snapshot()
      #expect(stopped.hasExited)
      #expect(stopped.exitCode == 0)
      #expect(Darwin.kill(child, 0) == -1 && errno == ESRCH)
      await transport.close()
    } catch {
      await transport.close()
      throw error
    }
  }

  @Test
  func responsiveDescendantIsReapedWithoutSpendingTheTerminationGrace() async throws {
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/bin/sh", arguments: ["-c", "/bin/sleep 30 & printf '%s\\n' \"$!\""],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 30_000))
    do {
      var lines = transport.inboundLines.makeAsyncIterator()
      let ready = try #require(try await lines.next())
      let descendant = try #require(Int32(ready))
      let started = ContinuousClock.now
      await transport.close()
      let stopped = await transport.snapshot()
      let supervisor = try #require(stopped.supervisorProcessID)
      #expect(started.duration(to: .now) < .seconds(5))
      #expect(stopped.state == .stopped)
      #expect(!stopped.terminationEscalated)
      #expect(Darwin.kill(descendant, 0) == -1 && errno == ESRCH)
      #expect(Darwin.kill(supervisor, 0) == -1 && errno == ESRCH)
    } catch {
      await transport.close()
      throw error
    }
  }

  @Test(arguments: 0..<40)
  func cleanEOFReapsTheSupervisorWithoutSpendingTheTerminationGrace(iteration: Int) async throws {
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/bin/sh",
        arguments: ["-c", "printf '%s\\n' \"$$\"; while read line; do :; done"],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 30_000))
    do {
      var lines = transport.inboundLines.makeAsyncIterator()
      let ready = try #require(try await lines.next())
      let processID = try #require(Int32(ready))
      let started = ContinuousClock.now

      await transport.close()

      let stopped = await transport.snapshot()
      let supervisorID = try #require(stopped.supervisorProcessID)
      #expect(started.duration(to: .now) < .seconds(5))
      #expect(stopped.state == .stopped)
      #expect(stopped.exitCode == 0)
      #expect(!stopped.terminationEscalated)
      #expect(Darwin.kill(processID, 0) == -1 && errno == ESRCH)
      #expect(Darwin.kill(supervisorID, 0) == -1 && errno == ESRCH)
    } catch {
      await transport.close()
      throw error
    }
  }

  @Test
  func closeTerminatesAndReapsEntireProcessGroup() async throws {
    let directory = FileManager.default.temporaryDirectory
      .appendingPathComponent(UUID().uuidString, isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }

    let childPIDFile = directory.appendingPathComponent("child.pid")
    let script = directory.appendingPathComponent("stubborn-app-server.sh")
    try Data(
      """
      #!/bin/sh
      trap '' TERM
      /bin/sh -c 'trap "" TERM; while :; do /bin/sleep 1; done' &
      child=$!
      printf '%s\\n' "$child" > "$CHILD_PID_FILE"
      while :; do /bin/sleep 1; done
      """.utf8
    ).write(to: script)
    try FileManager.default.setAttributes(
      [.posixPermissions: NSNumber(value: Int16(0o700))],
      ofItemAtPath: script.path
    )

    var environment = ProcessInfo.processInfo.environment
    environment["CHILD_PID_FILE"] = childPIDFile.path
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: script.path,
        arguments: [],
        environment: environment,
        workingDirectory: directory,
        terminationGraceMilliseconds: 100,
        killGraceMilliseconds: 2_000
      )
    )

    let running = try await waitForRunning(transport)
    let parentPID = try #require(running.processID)
    let supervisorPID = try #require(running.supervisorProcessID)
    let childPID = try await waitForPID(at: childPIDFile)
    #expect(parentPID != childPID)
    #expect(supervisorPID != parentPID)
    #expect(processExists(parentPID))
    #expect(processExists(childPID))

    await transport.close()

    let stopped = await transport.snapshot()
    #expect(stopped.state == .stopped)
    #expect(stopped.processGroupID == parentPID)
    #expect(stopped.terminationEscalated)
    #expect(await waitForProcessExit(parentPID))
    #expect(await waitForProcessExit(childPID))
    #expect(await waitForProcessExit(supervisorPID))
  }

  @Test(arguments: 0..<20)
  func closeDuringStartupDeliversEOFAndReapsTheOwnedProcess(iteration: Int) async throws {
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/bin/sh",
        arguments: ["-c", "while read line; do :; done"],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 500))
    try await Task.sleep(for: .milliseconds(1))

    await transport.close()

    let stopped = await transport.snapshot()
    #expect(stopped.state == .stopped)
    #expect(stopped.exitCode == 0)
    #expect(!stopped.terminationEscalated)
    if let processID = stopped.processID {
      #expect(Darwin.kill(processID, 0) == -1 && errno == ESRCH)
    }
    if let supervisorID = stopped.supervisorProcessID {
      #expect(Darwin.kill(supervisorID, 0) == -1 && errno == ESRCH)
    }
  }

  @Test
  func repeatedCloseIsIdempotent() async throws {
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/bin/sh",
        arguments: ["-c", "while read line; do :; done"],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 500,
        killGraceMilliseconds: 1_000
      )
    )
    let running = try await waitForRunning(transport)
    let processID = try #require(running.processID)

    await transport.close()
    await transport.close()

    let stopped = await transport.snapshot()
    #expect(stopped.state == .stopped)
    #expect(await waitForProcessExit(processID))
  }

  @Test
  func closeDoesNotWaitForBackpressuredProtocolWriter() async throws {
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/usr/bin/python3",
        arguments: [
          "-c",
          """
          import array, fcntl, os, select, signal, termios
          signal.signal(signal.SIGTERM, signal.SIG_IGN)
          select.select([0], [], [])
          while True:
              available = array.array("i", [0])
              fcntl.ioctl(0, termios.FIONREAD, available, True)
              if available[0] >= os.fstat(0).st_blksize:
                  break
          print("blocked", flush=True)
          select.select([], [], [])
          """,
        ],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 100,
        killGraceMilliseconds: 2_000,
        maximumMessageBytes: 8 * 1_024 * 1_024
      )
    )
    let blockedWrite = Task {
      try await transport.sendLine(String(repeating: "x", count: 4 * 1_024 * 1_024))
    }
    do {
      var lines = transport.inboundLines.makeAsyncIterator()
      // Child-observed bytes establish validation and a full pipe independently
      // of queue accounting. The child never consumes its input.
      try #require(try await lines.next() == "blocked")
      let running = try await waitForRunning(transport)
      let processID = try #require(running.processID)
      let started = ContinuousClock.now

      await transport.close()

      #expect(started.duration(to: .now) < .seconds(3))
      #expect(await waitForProcessExit(processID))
      if case .success = await blockedWrite.result {
        Issue.record("An incomplete protocol write must fail.")
      }
    } catch {
      await transport.close()
      _ = await blockedWrite.result
      throw error
    }
  }

  @Test
  func outboundProtocolLinesAreBoundedBeforeWrite() async throws {
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/bin/sh",
        arguments: ["-c", "while read line; do :; done"],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 500,
        killGraceMilliseconds: 1_000,
        maximumMessageBytes: 16
      )
    )
    _ = try await waitForRunning(transport)

    var rejected = false
    do {
      try await transport.sendLine(String(repeating: "x", count: 17))
    } catch {
      rejected = true
      #expect(error is CodexAppServerProcessTransportError)
    }
    #expect(rejected)

    await transport.close()
  }

  @Test
  func largeProtocolLineArrivesWithinTheRequestBudget() async throws {
    let directory = FileManager.default.temporaryDirectory
      .appendingPathComponent(UUID().uuidString, isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }

    let expected = String(repeating: "x", count: 4 * 1_024 * 1_024)
    let response = directory.appendingPathComponent("large-response.jsonl")
    try Data((expected + "\n").utf8).write(to: response)
    let script = directory.appendingPathComponent("large-response-app-server.sh")
    try Data(
      """
      #!/bin/sh
      /bin/cat "$RESPONSE_FILE"
      while :; do /bin/sleep 1; done
      """.utf8
    ).write(to: script)
    try FileManager.default.setAttributes(
      [.posixPermissions: NSNumber(value: Int16(0o700))],
      ofItemAtPath: script.path
    )
    var environment = ProcessInfo.processInfo.environment
    environment["RESPONSE_FILE"] = response.path
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: script.path,
        arguments: [],
        environment: environment,
        workingDirectory: directory,
        terminationGraceMilliseconds: 500,
        killGraceMilliseconds: 1_000
      )
    )
    _ = try await waitForRunning(transport)
    let clock = ContinuousClock()
    let started = clock.now
    var iterator = transport.inboundLines.makeAsyncIterator()
    let received = try #require(try await iterator.next())

    #expect(received == expected)
    // Keep enough headroom below the 30-second request budget for a loaded CI runner.
    #expect(started.duration(to: clock.now) < .seconds(25))
    await transport.close()
  }

  @Test(arguments: 0..<20)
  func shortLivedProcessDeliversItsFinalProtocolLine(iteration: Int) async throws {
    let expected = "response-\(iteration)"
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: "/usr/bin/printf",
        arguments: ["%s\\n", expected],
        workingDirectory: FileManager.default.temporaryDirectory,
        terminationGraceMilliseconds: 500,
        killGraceMilliseconds: 1_000
      )
    )
    var iterator = transport.inboundLines.makeAsyncIterator()

    let received: String?
    do {
      received = try await iterator.next()
    } catch {
      await transport.close()
      throw error
    }
    await transport.close()

    #expect(received == expected)
  }

  @Test(arguments: 0..<5)
  func ownerProcessDeathTerminatesTheEntireAppServerGroup(iteration: Int) async throws {
    let directory = FileManager.default.temporaryDirectory
      .appendingPathComponent("owner-death-\(iteration)-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: directory) }
    let owner = Process()
    owner.executableURL = URL(fileURLWithPath: "/bin/sleep")
    owner.arguments = ["30"]
    try owner.run()
    defer { if owner.isRunning { owner.terminate() } }

    let descendantPIDFile = directory.appendingPathComponent("descendant.pid")
    let script = directory.appendingPathComponent("app-server.sh")
    try Data(
      """
      #!/bin/sh
      trap '' TERM
      /bin/sh -c 'trap "" TERM; while :; do /bin/sleep 1; done' &
      printf '%s\n' "$!" > "$DESCENDANT_PID_FILE"
      while :; do /bin/sleep 1; done
      """.utf8
    ).write(to: script)
    try FileManager.default.setAttributes(
      [.posixPermissions: NSNumber(value: Int16(0o700))],
      ofItemAtPath: script.path
    )
    var environment = ProcessInfo.processInfo.environment
    environment["DESCENDANT_PID_FILE"] = descendantPIDFile.path
    let transport = try ManagedCodexAppServerTransport(
      configuration: .init(
        executable: script.path,
        arguments: [],
        environment: environment,
        workingDirectory: directory,
        terminationGraceMilliseconds: 100,
        killGraceMilliseconds: 2_000,
        ownerProcessID: owner.processIdentifier
      )
    )
    let running = try await waitForRunning(transport)
    let appServerPID = try #require(running.processID)
    let supervisorPID = try #require(running.supervisorProcessID)
    let descendantPID = try await waitForPID(at: descendantPIDFile)

    owner.terminate()
    let ownerExited = await waitForProcessExit(owner)
    #expect(ownerExited)
    if !ownerExited {
      owner.terminate()
      await transport.close()
      return
    }

    #expect(await waitForProcessExit(appServerPID))
    #expect(await waitForProcessExit(descendantPID))
    #expect(await waitForProcessExit(supervisorPID))
    await transport.close()
  }

  private func waitForRunning(
    _ transport: ManagedCodexAppServerTransport
  ) async throws -> CodexAppServerProcessSnapshot {
    for _ in 0..<500 {
      let snapshot = await transport.snapshot()
      if snapshot.state == .running {
        return snapshot
      }
      if snapshot.state == .failed {
        throw CodexAppServerProcessTransportError.launchFailed(
          snapshot.lastError ?? "Unknown launch failure."
        )
      }
      try await Task.sleep(for: .milliseconds(10))
    }
    throw CodexAppServerProcessTransportError.launchFailed(
      "Timed out waiting for the fixture process."
    )
  }

  private func waitForPID(at file: URL) async throws -> Int32 {
    for _ in 0..<500 {
      if let contents = try? String(contentsOf: file, encoding: .utf8),
        let processID = Int32(contents.trimmingCharacters(in: .whitespacesAndNewlines))
      {
        return processID
      }
      try await Task.sleep(for: .milliseconds(10))
    }
    throw CodexAppServerProcessTransportError.launchFailed(
      "Timed out waiting for the fixture child PID."
    )
  }

  private func waitForProcessExit(_ processID: Int32) async -> Bool {
    for _ in 0..<500 {
      if !processExists(processID) {
        return true
      }
      try? await Task.sleep(for: .milliseconds(10))
    }
    return false
  }

  private func waitForProcessExit(_ process: Process) async -> Bool {
    for _ in 0..<500 {
      if !process.isRunning {
        return true
      }
      try? await Task.sleep(for: .milliseconds(10))
    }
    return false
  }

  private func processExists(_ processID: Int32) -> Bool {
    errno = 0
    if kill(processID, 0) == 0 {
      return true
    }
    return errno != ESRCH
  }
}
