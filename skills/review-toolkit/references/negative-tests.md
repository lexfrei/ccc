# Negative-test controls

For a negative test, pair a mutation that disables the target mechanism with a control that keeps it working but breaks a prerequisite: each must make the test fail, not accept the prerequisite failure as the expected denial; demonstrate this with the test's actual executable logic and controlled responses when a safe local fixture suffices.

Trace repeated operations between precheck and action: resolving a name or rereading a file, object or credential checks the action's premise only if the action consumes the checked result.

For example, successful `getent` followed by `curl` on the hostname does not rule out a second DNS failure: a timeout without an HTTP response or connection is not by itself proof of TCP policy denial.
