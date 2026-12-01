# Keithley 2461 Battery Cycler

The battery cycler runs a CSV test profile against a Keithley 2461 SourceMeter.
The MQTT edition splits the work into three standalone processes: the SMU
manager owns SCPI and measurements, the test manager applies the test sequence
and advancement rules, and the logger writes measurements to CSV.

The existing direct runner (main.py) remains available for installations
that do not use MQTT. For the three-process system, use the programs and
configuration files described below.

## Requirements

- Python 3.10 or newer.
- A reachable MQTT 3.1.1 broker. The examples use 127.0.0.1:1883.
- A Keithley 2461 with its native SCPI command set and reachable raw TCP port,
  normally 5025.
- Install requirements.txt in the environment used to run the services:

  ~~~bash
  python -m pip install -r requirements.txt
  ~~~

The measurement logger and test manager can run on separate hosts if they can
reach the same broker. The SMU manager must also reach the instrument.

## Programs and configuration

Run each process from this directory. Each has a separate INI file:

| Program | Configuration | Responsibility |
| --- | --- | --- |
| smu_manager.py | configs/smu.ini | Connect to the SMU, accept configure/shutdown commands, publish measurements, and make a local safe-off attempt if MQTT fails |
| test_manager.py | configs/test.ini | Load the profile, apply phase timing, software limits, hardware-trip rules, and send SMU commands |
| measurement_logger.py | configs/logger.ini | Subscribe to measurements and append them to CSV |

Edit the SMU IP address in configs/smu.ini, the profile path in
configs/test.ini, and the output CSV path in configs/logger.ini. Set the
same smu-id, MQTT host/port, credentials, and matching compliance ceilings
in all three files. Use a unique MQTT client ID for every running instance.
Configure broker authentication and topic access controls for the command
topic; anyone allowed to publish there can change or stop the SMU output.
The sample profiles and limits are examples; check them against the actual
battery and fixture.

Start a reachable MQTT broker first, then open three terminals in this folder:

~~~bash
python smu_manager.py --config configs/smu.ini
python measurement_logger.py --config configs/logger.ini
python test_manager.py --config configs/test.ini
~~~

The test manager accepts --step-file to override the profile in its INI:

~~~bash
python test_manager.py --step-file profiles/cycle.csv
~~~

The logger accepts --smu-id to override the topic ID and
--output-file to choose a CSV destination. A relative output-file argument is
resolved from the current working directory:

~~~bash
python measurement_logger.py --smu-id 02 --output-file output/cycle-02.csv
~~~

The test profile, logger output, and SMU topic ID can be overridden without
editing their INI files. MQTT broker settings still come from each service's
configuration.

Attach arbitrary JSON metadata to the run with --tags. The value is included
in each configuration command and copied by the SMU manager into measurement
messages:

~~~bash
python test_manager.py --tags '{"campaign":"cycling-2026","cell":"A03"}'
~~~

The logger stores the JSON value compactly in a tags column. If --tags is not
provided, that field is left blank. The output CSV header is
timestamp,idphase,state,current,voltage,tags. Existing five-column logger CSVs
are migrated with blank tags for historical rows; for other CSV schemas, choose
a new output-file path.

The test manager waits for the matching SMU to report ready. It then executes
the configured profile. At completion or on a handled error/interruption, it
asks the SMU manager to shut down. Stop a standalone logger with Ctrl+C.

All services also support --help. Relative profile paths in the test INI are
resolved from the current working directory. Relative logger output paths are
resolved from the directory containing configs/logger.ini.

## MQTT topics and messages

The numeric SMU ID is preserved in topic names. With smu-id = 01, the topics
are:

| Topic | Direction | Purpose |
| --- | --- | --- |
| smu/01/commands | Test manager → SMU manager | Configure a source phase or request safe shutdown |
| smu/01/measurements | SMU manager → test manager and logger | Timestamped measurements, phase ID, state, and sequence |
| smu/01/status | SMU manager → test manager | Ready announcement and command acknowledgments |
| test/01/heartbeat | Test manager → SMU manager | Lets the SMU manager detect an abandoned or failed test controller |

Messages use JSON and QoS 1. The SMU manager publishes measurements at the
sampling-time interval in its INI. Measurement records contain run_id,
sequence, timestamp (Unix seconds), idphase, state, current (A), and voltage
(V), with the optional tags JSON value. The logger writes
timestamp,idphase,state,current,voltage,tags.

The MQTT mqtt-timeout setting bounds broker acknowledgment waits for
published messages and sets the MQTT keepalive interval. If the broker cannot
be reached at startup, the SMU manager makes a best-effort direct safe-off
attempt. If the broker disconnects or message acknowledgment times out while
the service is active, it attempts the instrument shutdown sequence locally.
The SMU manager also shuts down if test-manager heartbeats stop for
controller-timeout seconds. Set that longer than heartbeat-interval and
allow room for the configured MQTT timeout.

## Test profile and execution rules

The test manager reads the existing CSV profile format, including the optional
sw_compliance column:

~~~csv
duration,mode,source,compliance,meas_lb,meas_up,compliance_lim,compliance_t,sw_compliance
5,MEAS,,,,,,,
30,CURR,0.1,4.2,2.5,4.25,0.01,10,0.2
15,VOLT,4.0,0.2,-0.2,0.2,0.001,10,4.2
0,STOP,,,,,,,
~~~

CURR, VOLT, MEAS, and STOP retain their existing meanings. duration
is the initial phase duration in seconds, or -1 for no duration deadline.
meas_lb and meas_up are inclusive bounds on voltage in CURR and current
in VOLT. Crossing a bound switches the source function and enters VSWL or
CSWL; equality does not switch. The source is set to the crossed bound.

compliance sets the initial hardware compliance. sw_compliance optionally
sets the compliance after a software-limit transition; the corresponding
global ceiling from the test manager and SMU manager configurations caps the
applied value. If the optional value is absent, the test manager requests the
matching global ceiling. compliance_lim is the independent magnitude cutoff:
CSWL ends when abs(voltage) < compliance_lim, and VSWL ends when
abs(current) < compliance_lim. compliance_t ends a software-limit phase
after that many seconds. The original duration no longer ends a phase after a
software-limit transition.

For initial phases, VLIM/ILIM hardware-trip cutoffs and the continuous-trip
timer keep their existing behavior for finite-duration steps. The timer resets
when the trip clears. As before, indefinite initial phases do not use this
hardware-trip termination rule. MEAS samples zero-current sourcing until its
duration ends. STOP ends the test. These phase rules reside in the test
manager; the SMU manager only applies configurations and samples the instrument.

## Safe behavior and operation

The SMU manager connects to MQTT before enabling the instrument. The instrument
setup and shutdown use the existing Keithley sequences. Shutdown stops
continuous triggering, selects high impedance, switches output off, restores
the trigger preference, and closes the TCP connection. The test manager sends
periodic heartbeats while it runs. MQTT loss, a missed broker acknowledgment,
a controller timeout, or a handled test interruption leads to a shutdown
attempt.

A network or power failure can prevent any software from reaching the
instrument. Use the instrument's interlock and lab emergency-stop procedure as
appropriate. Verify the complete wiring, polarity, current/voltage limits, and
thermal protections before connecting a battery.

## Validation and visualization

Validate the input profile before a hardware run:

~~~bash
python main.py --check-input --config examples/config.example.ini --input examples/steps.example.csv
~~~

That legacy command runs the direct SCPI runner's validator and does not
connect when --check-input is supplied. The MQTT test manager validates the
profile on startup.

See the plotting guide (../plots/README.md) for the Python and MATLAB tools used
to plot profiles and logged measurements. The direct runner remains available
for its command-line workflow, while these three services provide the MQTT
split-process interface.
