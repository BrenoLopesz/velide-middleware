class FarmaxEvidenceError(ValueError):
    kind = "SOURCE_CONFLICT"


class FarmaxDeliveryMissing(FarmaxEvidenceError):
    """An INSERT log may outlive its delivery. Absence alone proves no cancellation."""


class FarmaxWaitingError(FarmaxEvidenceError):
    kind = "WAITING_FOR_SOURCE"


class FarmaxMappingMissing(FarmaxEvidenceError):
    kind = "MAPPING_MISSING"
