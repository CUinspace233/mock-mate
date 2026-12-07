import asyncio

from fastapi import APIRouter, HTTPException, status
from openai import APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError

from database.schemas import ApiProvider, ListModelsRequest, ListModelsResponse
from utility.llm import list_models

router = APIRouter()


@router.post("/models", response_model=ListModelsResponse)
async def fetch_provider_models(request: ListModelsRequest) -> ListModelsResponse:
    """Validate an API key and return compatible chat models for the selected provider."""
    api_key = request.api_key.strip()
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API key is required.",
        )

    try:
        provider, models = await asyncio.to_thread(
            list_models,
            api_key,
            request.api_provider.value if request.api_provider else None,
        )
        return ListModelsResponse(provider=ApiProvider(provider), models=models)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key for the selected provider.",
        ) from exc
    except APIStatusError as exc:
        if exc.status_code in (400, 401, 403):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API key or insufficient permissions for the selected provider.",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Provider API error ({exc.status_code}): {exc.message}",
        ) from exc
    except (APIConnectionError, APITimeoutError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach provider API. Please check network connectivity.",
        ) from exc
