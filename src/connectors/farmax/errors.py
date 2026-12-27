class FarmaxEvidenceError(ValueError):
    kind = "SOURCE_CONFLICT"


class FarmaxWaitingError(FarmaxEvidenceError):
    kind = "WAITING_FOR_SOURCE"


class FarmaxDeliveryMissing(FarmaxWaitingError):
    """An INSERT log may outlive its delivery. Absence alone proves no cancellation."""
    kind = "HEADER"


class FarmaxItemsPending(FarmaxWaitingError):
    kind = "ITEMS"


class FarmaxItemDetailsPending(FarmaxWaitingError):
    kind = "DETAILS"


class FarmaxClocksPending(FarmaxWaitingError):
    kind = "CLOCKS"


class FarmaxCheckoutPending(FarmaxWaitingError):
    kind = "CHECKOUT_PENDING"


class FarmaxReturnRecorded(FarmaxWaitingError):
    kind = "RETURN_RECORDED"


class FarmaxMappingMissing(FarmaxEvidenceError):
    kind = "MAPPING_MISSING"
