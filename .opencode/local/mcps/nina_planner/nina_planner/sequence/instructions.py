"""N.I.N.A. sequence-item factories: one function per instruction or condition.

Each returns the JSON node dict N.I.N.A.'s sequencer expects — a type name
plus its properties — with no side effects; ``builders``/``targets`` compose
them into a runnable sequence.
"""

from typing import Any

from .nodes import _azalt_coordinates, _child, _container_base

### instructions


def connect_all_equipment() -> dict[str, Any]:
    """Instruction that connects every equipment device the profile declares."""
    return _child(
        "NINA.Sequencer.SequenceItem.Connect.ConnectAllEquipment, NINA.Sequencer"
    )


def unpark_scope() -> dict[str, Any]:
    """Instruction that unparks the mount."""
    return _child("NINA.Sequencer.SequenceItem.Telescope.UnparkScope, NINA.Sequencer")


def park_scope() -> dict[str, Any]:
    """Instruction that parks the mount — the sequence's closing maneuver."""
    return _child("NINA.Sequencer.SequenceItem.Telescope.ParkScope, NINA.Sequencer")


def home_scope() -> dict[str, Any]:
    """Instruction that drives the mount to home (a calibration, not a park)."""
    # What FindHome is and when it is emitted: see the canonical policy
    # block above sequence_park_scope in builders.py.
    return _child("NINA.Sequencer.SequenceItem.Telescope.FindHome, NINA.Sequencer")


def warm_camera() -> dict[str, Any]:
    """Instruction that warms the camera to ambient immediately (``Duration`` 0)."""
    return _child("NINA.Sequencer.SequenceItem.Camera.WarmCamera, NINA.Sequencer") | {
        "Duration": 0,
    }


def cool_camera(temperature: float) -> dict[str, Any]:
    """Instruction that cools the camera to ``temperature`` (Celsius, ``Duration`` 0)."""
    return _child("NINA.Sequencer.SequenceItem.Camera.CoolCamera, NINA.Sequencer") | {
        "Temperature": temperature,
        "Duration": 0,
    }


def start_guiding(calibration: bool = False) -> dict[str, Any]:
    """Instruction that starts autoguiding, optionally forcing a recalibration."""
    return _child("NINA.Sequencer.SequenceItem.Guider.StartGuiding, NINA.Sequencer") | {
        "ForceCalibration": calibration
    }


def stop_guiding() -> dict[str, Any]:
    """Instruction that stops autoguiding."""
    return _child("NINA.Sequencer.SequenceItem.Guider.StopGuiding, NINA.Sequencer")


def set_tracking(mode: int) -> dict[str, Any]:
    """Instruction that sets the mount's tracking rate.

    ``mode`` is the ASCOM tracking mode code: 0 sidereal, 1 lunar, 2 solar,
    3 King, 4 stopped.
    """
    # ASCOM tracking modes (per GET /equipment/mount/tracking in
    # scripts/api_spec.yaml): 0=Sidereal, 1=Lunar, 2=Solar, 3=King,
    # 4=Stopped.
    return _child(
        "NINA.Sequencer.SequenceItem.Telescope.SetTracking, NINA.Sequencer"
    ) | {
        "TrackingMode": mode,
    }


def slew_and_center() -> dict[str, Any]:
    """Instruction that slews to the target and plate-solves to center it."""
    return _child("NINA.Sequencer.SequenceItem.Platesolving.Center, NINA.Sequencer") | {
        "Inherited": True,
    }


def slew_center_and_rotate() -> dict[str, Any]:
    """Instruction that centers by solving *and* rotates to the position angle."""
    return _child(
        "NINA.Sequencer.SequenceItem.Platesolving.CenterAndRotate, NINA.Sequencer"
    ) | {
        "Inherited": True,
    }


def slew_to_azalt(az: float, alt: float) -> dict[str, Any]:
    """Instruction that slews to an alt-az position; ``az``/``alt`` in degrees."""
    return _child(
        "NINA.Sequencer.SequenceItem.Telescope.SlewScopeToAltAz, NINA.Sequencer"
    ) | {"Coordinates": _azalt_coordinates(az, alt)}


def run_autofocus() -> dict[str, Any]:
    """Instruction that runs an autofocus run on the current filter."""
    return _child("NINA.Sequencer.SequenceItem.Autofocus.RunAutofocus, NINA.Sequencer")


def annotation() -> dict[str, Any]:
    """Textless annotation — a visual separator between steps in the run log."""
    return _child("NINA.Sequencer.SequenceItem.Utility.Annotation, NINA.Sequencer") | {
        "Text": None
    }


def switch_filter(
    # filter_name=None emits `Filter: null` — N.I.N.A.'s own "no filter":
    # SwitchFilter.Execute throws SequenceItemSkippedException and the child
    # is SKIPPED, so the wheel is left where it is. That is the shape to use
    # inside SmartExposure, which reads Items[0] positionally and cannot
    # tolerate the child being absent (see smart_exposure).
    filter_name: str | None,
    filter_position: int | None,
) -> dict[str, Any]:
    """SwitchFilter instruction selecting ``filter_name`` at ``filter_position``.

    ``filter_name=None`` emits N.I.N.A.'s own "no filter" so the item is
    SKIPPED and the wheel stays put — see the note above.
    """
    return _child(
        "NINA.Sequencer.SequenceItem.FilterWheel.SwitchFilter, NINA.Sequencer"
    ) | {
        "Filter": None
        if filter_name is None
        else (
            _child("NINA.Core.Model.Equipment.FilterInfo, NINA.Core")
            | {"_name": filter_name, "_position": filter_position}
        )
    }


def close_cover() -> dict[str, Any]:
    """Instruction that closes the flat panel/cover (N.I.N.A. validates it can)."""
    # NINA validates the flat device is connected and can open/close.
    return _child("NINA.Sequencer.SequenceItem.FlatDevice.CloseCover, NINA.Sequencer")


def open_cover() -> dict[str, Any]:
    """Instruction that opens the flat panel/cover."""
    return _child("NINA.Sequencer.SequenceItem.FlatDevice.OpenCover, NINA.Sequencer")


def sky_flats(count: int, filter_name: str, filter_position: int) -> dict[str, Any]:
    """Twilight sky-flat container: ``count`` FLAT exposures on one filter.

    N.I.N.A. picks each exposure's duration (0–30 s) to hit a 50 % histogram
    target; dithering is disabled for flats.
    """
    return _container_base(
        ctype="NINA.Sequencer.SequenceItem.FlatDevice.SkyFlat, NINA.Sequencer",
        name="Twilight Sky Flats",
        instructions=[
            annotation(),
            annotation(),
            switch_filter(filter_name, filter_position),
            annotation(),
            _container_base(
                ctype="NINA.Sequencer.Container.SequentialContainer, NINA.Sequencer",
                conditions=[loop_for_iterations(count)],
                instructions=[take_exposure(0.0, "FLAT")],
            ),
        ],
    ) | {
        "MinExposure": 0.0,
        "MaxExposure": 30.0,
        "HistogramTargetPercentage": 0.5,
        "HistogramTolerancePercentage": 0.1,
        "ShouldDither": False,
        "DitherPixels": 5.0,
        "DitherSettleTime": 10.0,
    }


### wait


def wait_until_safe() -> dict[str, Any]:
    """Wait instruction that blocks until the safety monitor reports safe."""
    return _child(
        "NINA.Sequencer.SequenceItem.SafetyMonitor.WaitUntilSafe, NINA.Sequencer"
    )


def wait_until_above_horizon(degrees: float) -> dict[str, Any]:
    """Wait instruction that blocks until the target clears ``degrees`` altitude."""
    return _child(
        "NINA.Sequencer.SequenceItem.Utility.WaitUntilAboveHorizon, NINA.Sequencer"
    ) | {
        "HasDsoParent": True,
        "Data": _child(
            "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer"
        )
        | {"Offset": degrees, "Comparator": 3},
    }


def wait_until_above_altitude(degrees: float) -> dict[str, Any]:
    """Wait instruction that blocks until altitude rises above ``degrees``."""
    return _child(
        "NINA.Sequencer.SequenceItem.Utility.WaitForAltitude, NINA.Sequencer"
    ) | {
        "HasDsoParent": True,
        "AboveOrBelow": ">",
        "Data": _child(
            "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer"
        )
        | {"Offset": degrees, "Comparator": 3},
    }


def wait_until_time(source: str) -> dict[str, Any]:
    """Wait instruction that blocks until the named date/time provider fires."""
    return _child("NINA.Sequencer.SequenceItem.Utility.WaitForTime, NINA.Sequencer") | {
        "MinutesOffset": 0,
        "SelectedProvider": _child(source),
    }


def wait_until_dusk() -> dict[str, Any]:
    """Wait until the dusk provider (sun below the horizon)."""
    return wait_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.DuskProvider, NINA.Sequencer"
    )


def wait_until_dawn() -> dict[str, Any]:
    """Wait until the dawn provider (sun below the horizon before sunrise)."""
    return wait_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.DawnProvider, NINA.Sequencer"
    )


def wait_until_sunset() -> dict[str, Any]:
    """Wait until the sunset provider."""
    return wait_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.SunsetProvider, NINA.Sequencer"
    )


def wait_if_sun_altitude(degrees: float, comparator: int) -> dict[str, Any]:
    """Wait instruction keyed on the sun's altitude in ``degrees``.

    ``comparator`` is N.I.N.A.'s comparison code (3 = above, 1 = below).
    """
    return _child(
        "NINA.Sequencer.SequenceItem.Utility.WaitForSunAltitude, NINA.Sequencer"
    ) | {
        "Data": _child(
            "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer"
        )
        | {"Offset": degrees, "Comparator": comparator}
    }


def wait_if_sun_altitude_above(degrees: float) -> dict[str, Any]:
    """Sun-altitude wait using the above comparator (3)."""
    return wait_if_sun_altitude(degrees, 3)


def wait_if_sun_altitude_below(degrees: float) -> dict[str, Any]:
    """Sun-altitude wait using the below comparator (1)."""
    return wait_if_sun_altitude(degrees, 1)


def wait_for_timespan(seconds: float) -> dict[str, Any]:
    """Wait instruction that sleeps for ``seconds``."""
    return _child(
        "NINA.Sequencer.SequenceItem.Utility.WaitForTimeSpan, NINA.Sequencer"
    ) | {
        "Time": int(seconds),
    }


### conditions


def loop_until_sun_altitude(degrees: float, comparator: int) -> dict[str, Any]:
    """Loop condition keyed on the sun's altitude in ``degrees``.

    ``comparator`` is N.I.N.A.'s comparison code (3 = above, 1 = below).
    """
    return _child("NINA.Sequencer.Conditions.SunAltitudeCondition, NINA.Sequencer") | {
        "Data": _child(
            "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer"
        )
        | {"Offset": degrees, "Comparator": comparator}
    }


def loop_until_sun_altitude_above(degrees: float) -> dict[str, Any]:
    """Sun-altitude loop condition using the above comparator (3)."""
    return loop_until_sun_altitude(degrees, 3)


def loop_until_sun_altitude_below(degrees: float) -> dict[str, Any]:
    """Sun-altitude loop condition using the below comparator (1)."""
    return loop_until_sun_altitude(degrees, 1)


def loop_until_time(source: str, minutes: float) -> dict[str, Any]:
    """Loop condition that ends when the provider fires, offset by ``minutes``."""
    return _child("NINA.Sequencer.Conditions.TimeCondition, NINA.Sequencer") | {
        "MinutesOffset": minutes,
        "SelectedProvider": _child(source),
    }


def loop_until_sunset(minutes: float = 0) -> dict[str, Any]:
    """Loop until sunset plus ``minutes``."""
    return loop_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.SunsetProvider, NINA.Sequencer",
        minutes,
    )


def loop_until_sunrise(minutes: float = 0) -> dict[str, Any]:
    """Loop until sunrise plus ``minutes``."""
    return loop_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.SunriseProvider, NINA.Sequencer",
        minutes,
    )


def loop_until_dawn(minutes: float = 0) -> dict[str, Any]:
    """Loop until astronomical dawn plus ``minutes``."""
    return loop_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.DawnProvider, NINA.Sequencer", minutes
    )


def loop_until_dusk(minutes: float = 0) -> dict[str, Any]:
    """Loop until astronomical dusk plus ``minutes``."""
    return loop_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.DuskProvider, NINA.Sequencer", minutes
    )


def loop_until_meridian(minutes: float = 0) -> dict[str, Any]:
    """Loop until the meridian crossing plus ``minutes``."""
    return loop_until_time(
        "NINA.Sequencer.Utility.DateTimeProvider.MeridianProvider, NINA.Sequencer",
        minutes,
    )


def loop_while_safe() -> dict[str, Any]:
    """Loop condition that holds while the safety monitor reports safe."""
    return _child("NINA.Sequencer.Conditions.SafetyMonitorCondition, NINA.Sequencer")


def loop_while_above_horizon(degrees: float) -> dict[str, Any]:
    """Loop condition that holds while the target stays above ``degrees``."""
    return _child("NINA.Sequencer.Conditions.AboveHorizonCondition, NINA.Sequencer") | {
        "HasDsoParent": True,
        "Data": _child(
            "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer"
        )
        | {"Offset": degrees, "Comparator": 3},
    }


def loop_while_above_altitude(degrees: float) -> dict[str, Any]:
    """Loop condition that holds while altitude stays above ``degrees``."""
    return _child("NINA.Sequencer.Conditions.AltitudeCondition, NINA.Sequencer") | {
        "HasDsoParent": True,
        "Data": _child(
            "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer"
        )
        | {"Offset": degrees, "Comparator": 3},
    }


def loop_for_iterations(count: int) -> dict[str, Any]:
    """Loop condition that runs the container exactly ``count`` times."""
    return _child("NINA.Sequencer.Conditions.LoopCondition, NINA.Sequencer") | {
        "CompletedIterations": 0,
        "Iterations": count,
    }


def dither_after_exposures(exposures: int) -> dict[str, Any]:
    """Dither trigger after every ``exposures`` frames; 0 means never dither."""
    return _child(
        "NINA.Sequencer.Trigger.Guider.DitherAfterExposures, NINA.Sequencer"
    ) | {"AfterExposures": exposures}


def take_exposure(
    exposure: float,
    image_type: str,
    *,
    gain: int | None = None,
    offset: int | None = None,
    binning: int | None = None,
) -> dict[str, Any]:
    """Single exposure with optional gain, offset and square binning overrides."""
    return _child(
        "NINA.Sequencer.SequenceItem.Imaging.TakeExposure, NINA.Sequencer"
    ) | {
        "ImageType": image_type,
        "ExposureTime": exposure,
        "Gain": -1 if gain is None else gain,
        "Offset": -1 if offset is None else offset,
        "ExposureCount": 0,
        "Binning": _child("NINA.Core.Model.Equipment.BinningMode, NINA.Core")
        | {
            "X": 1 if binning is None else binning,
            "Y": 1 if binning is None else binning,
        },
    }


def smart_exposure(
    count: int,
    exposure: float,
    image_type: str,
    filter_name: str | None = None,
    filter_position: int | None = None,
    dither: int = 0,
    *,
    gain: int | None = None,
    offset: int | None = None,
    binning: int | None = None,
) -> dict[str, Any]:
    """Container of ``count`` exposures, with optional filter switch and dither.

    Both children are ALWAYS emitted — N.I.N.A. validates them positionally
    and a missing one aborts the run silently (see the note below). ``dither``
    is an exposure count, 0 disabling the trigger; ``filter_name=None`` leaves
    the wheel untouched.
    """
    # N.I.N.A.'s SmartExposure.Validate() reads its children POSITIONALLY
    # (`Triggers[0]` as the dither trigger, `Items[0]` as SwitchFilter,
    # `Items[1]` as TakeExposure) and dereferences them unconditionally, so
    # both children are always emitted — a missing one throws out of
    # validation and aborts the whole run silently (SEQUENCE-STARTING ->
    # FINISHED, step stays CREATED).
    #   * dither=0: AfterExposures=0 is N.I.N.A.'s own "never" (Validate
    #     checks `if (dither.AfterExposures > 0)`).
    #   * filter_name=None ("don't touch the wheel"): the SwitchFilter child
    #     carries Filter=null, which N.I.N.A. skips (SequenceItemSkipped ->
    #     Status=SKIPPED) instead of failing — covered/shutter darks expose
    #     with the wheel exactly where it was.
    return _container_base(
        ctype="NINA.Sequencer.SequenceItem.Imaging.SmartExposure, NINA.Sequencer",
        name="Smart Exposure",
        conditions=[loop_for_iterations(count)],
        triggers=[dither_after_exposures(dither)],
        instructions=[
            switch_filter(filter_name, filter_position),
            take_exposure(
                exposure,
                image_type,
                gain=gain,
                offset=offset,
                binning=binning,
            ),
        ],
    )


### ninaapi


def send_event(text: str) -> dict[str, Any]:
    """Instruction from the ninaAPI plugin that logs ``text`` as a sequence event."""
    return _child("ninaAPI.SequenceItems.SendEventInstruction, ninaAPI") | {
        "Message": text
    }


def _step_word(count: int) -> str:
    return f"{count} step" if count == 1 else f"{count} steps"


def run_starting_event(step_count: int) -> dict[str, Any]:
    """Announce the composed run, before its first step runs.

    Lives in the Start area, so the Target area keeps holding the steps and
    nothing else. Not emitted for an empty run (the park).
    """
    return send_event(f"RUN-STARTING: {_step_word(step_count)}")


def run_finished_event(step_count: int) -> dict[str, Any]:
    """Announce that the run is exhausted and the End area is about to run.

    Emitted from the head of the End area — the one place N.I.N.A. reaches
    only when the Target area has nothing left, including steps skipped as
    already complete and steps whose window has passed. So unlike a segment's
    ``ACQUISITION-FINISHED``, this one really does mean "no step behind it":
    the scope is idling before park/warm, which is the night loop's
    re-selection point. It fires before the bounded "On Safe" wait and before
    parking, while there is still night left to plan with.

    An empty request (the park) has no steps and never emits it, so a park
    can never be mistaken for a finished run.
    """
    return send_event(f"RUN-FINISHED: {_step_word(step_count)} complete")


### plugin


def end_instruction(name: str) -> dict[str, Any]:
    """Sequencer+ instruction that runs the named end-instruction set."""
    return _child(
        "NINA.Plugin.SequencerPlus.EndInstructionSet, NINA.Plugin.SequencerPlus"
    ) | {"InstructionSetName": name}


def declare_variable(name: str, value: str) -> dict[str, Any]:
    """Define a Sequencer+ variable — the symbol every later read resolves to.

    A ``Get into Array`` finds its result variable with a raw symbol lookup
    (``Symbol.FindSymbol(VExpr.Expression, parent)``), so the variable must
    already exist: without this the read fails with "Result Variable is not
    defined". ``value`` is the initial value expression, evaluated when this
    instruction runs.

    Both node properties the countdown depends on — keeping ``Parent`` and
    ordering it AFTER ``Identifier`` — are arranged centrally in
    ``nodes._add_refs``; see that docstring for the JSON.NET rules.
    """
    return _child(
        "NINA.Plugin.SequencerPlus.SetVariable, NINA.Plugin.SequencerPlus"
    ) | {"Identifier": name, "OriginalDefinition": value}


def loop_while_expression(expression: str) -> dict[str, Any]:
    """Loop while ``expression`` is true.

    ``expression`` is an expression (``n > 0``), not a quoted string: a quoted
    literal evaluates to its own text, which is never ``0`` and so never
    ends the loop.
    """
    return _child("NINA.Plugin.SequencerPlus.LoopWhile, NINA.Plugin.SequencerPlus") | {
        "PredicateExpr": _child(
            "NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus"
        )
        | {"Expression": expression, "Type": "Any"}
    }


def initialize_array(name: str) -> dict[str, Any]:
    """Create (or empty) a Sequencer+ array.

    ``name`` is an *expression*, and the array instructions read it back
    through ``Expr.StringValue`` — so it has to evaluate to a string, i.e. a
    quoted literal (``'count'``), not a bare identifier.
    """
    return _child(
        "NINA.Plugin.SequencerPlus.InitializeArray, NINA.Plugin.SequencerPlus"
    ) | {
        "NameExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": name, "Type": "Any"}
    }


def get_array(name: str, index: int, variable: str) -> dict[str, Any]:
    """Read ``array[index]`` into a variable.

    ``variable`` is a raw symbol name, not an expression: the plugin looks it
    up verbatim with ``Symbol.FindSymbol``, so it must equal the
    ``Identifier`` of a ``declare_variable`` already in scope — ``n``, never
    ``"n"``.
    """
    return _child("NINA.Plugin.SequencerPlus.GetArray, NINA.Plugin.SequencerPlus") | {
        "NameExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": name, "Type": "Any"},
        "IExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": str(index), "Type": "Any"},
        "VExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": variable, "Type": "Any"},
    }


def put_array(name: str, index: int, value: str) -> dict[str, Any]:
    """Write ``value`` into ``array[index]``.

    ``value`` is an expression — a literal count (``'5'``) or a countdown
    step (``n-1``) — not a raw value.
    """
    return _child("NINA.Plugin.SequencerPlus.PutArray, NINA.Plugin.SequencerPlus") | {
        "NameExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": name, "Type": "Any"},
        "IExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": str(index), "Type": "Any"},
        "VExpr": _child("NINA.Plugin.SequencerPlus.Expr, NINA.Plugin.SequencerPlus")
        | {"Expression": value, "Type": "Any"},
    }
