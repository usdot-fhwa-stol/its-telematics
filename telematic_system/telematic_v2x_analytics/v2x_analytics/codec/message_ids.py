"""J2735 (2024) ids that select the type of an open-type field.

asn1tools doesn't resolve these table constraints, so they are listed here, from the standard's
MessageTypes (DSRCmsgID), BSMpartIIExtension and CCMpartIIExtension sets.
"""

# MessageFrame.messageId -> type of MessageFrame.value
MSG_ID_TO_TYPE: dict[int, str] = {
    18: "MapData",
    19: "SPAT",
    20: "BasicSafetyMessage",
    21: "CommonSafetyRequest",
    22: "EmergencyVehicleAlert",
    23: "IntersectionCollision",
    24: "NMEAcorrections",
    25: "ProbeDataManagement",
    26: "ProbeVehicleData",
    27: "RoadSideAlert",
    28: "RTCMcorrections",
    29: "SignalRequestMessage",
    30: "SignalStatusMessage",
    31: "TravelerInformation",
    32: "PersonalSafetyMessage",
    33: "RoadSafetyMessage",
    34: "RoadWeatherMessage",
    35: "ProbeDataConfigMessage",
    36: "ProbeDataReportMessage",
    37: "TollAdvertisementMessage",
    38: "TollUsageMessage",
    39: "TollUsageAckMessage",
    40: "CooperativeControlMessage",
    41: "SensorDataSharingMessage",
    42: "ManeuverSharingAndCoordinatingMessage",
    43: "RoadGeometryAndAttributes",
    44: "PersonalSafetyMessage2",
    45: "TrafficSignalPhaseAndTiming",
    46: "SignalControlAndPrioritizationRequest",
    47: "SignalControlAndPrioritizationStatus",
    48: "RoadUserChargingConfigMessage",
    49: "RoadUserChargingReportMessage",
    50: "TrafficLightStatusMessage",
    **{240 + i: f"TestMessage{i:02d}" for i in range(16)},
}

# BSM partII-Id -> type of partII-Value
BSM_PART_II: dict[int, str] = {
    0: "VehicleSafetyExtensions",
    1: "SpecialVehicleExtensions",
    2: "SupplementalVehicleExtensions",
}

# CooperativeControlMessage partII-Id -> type of partII-Value: the BSM's member names, other types
CCM_PART_II: dict[int, str] = {
    0: "VehicleSafetyExtensions",
    1: "LightVehicleCCMExtensions",
    2: "HeavyTruckCCMExtensions",
}
