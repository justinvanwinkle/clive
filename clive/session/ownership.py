class ResourceOwner:
    """Close owned resources in reverse acquisition order.

    Callers serialize registration and shutdown. Managed resources may
    do their own synchronized work on other threads.
    """

    def __init__(self):
        self._resources = []
        self._closed = False

    def add(self, resource):
        if self._closed:
            message = "cannot add a resource to a closed owner"
            raise RuntimeError(message)
        self._resources.append(resource)

    def close(self):
        if self._closed:
            return
        self._closed = True
        errors = []
        while self._resources:
            resource = self._resources.pop()
            try:
                resource.close()
            except BaseException as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            message = "could not close session resources"
            raise BaseExceptionGroup(message, errors)
