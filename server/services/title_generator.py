"""AI-powered conversation title generation.

Uses Claude to generate concise, descriptive titles for conversations
based on the first user message.

Supports both direct Anthropic API and Databricks FMAPI (Foundation Model API).
When running in Databricks Apps, uses the user's OAuth token for authentication.
"""

import asyncio
import logging
import os
from typing import Optional

from openai import AsyncOpenAI

logger = logging.getLogger(__name__)


def _get_model() -> str:
  """Get the model to use for title generation."""
  return os.environ.get('LM_STUDIO_MODEL', 'openai/gpt-oss-20b')


def _create_client(
  databricks_host: Optional[str] = None,
  databricks_token: Optional[str] = None,
) -> AsyncOpenAI:
  """Create an OpenAI-compatible client pointing at LM Studio."""
  base_url = os.environ.get('LM_STUDIO_URL', 'http://localhost:1234/v1')
  return AsyncOpenAI(base_url=base_url, api_key='lm-studio')


async def generate_title(
  message: str,
  max_length: int = 40,
  databricks_host: Optional[str] = None,
  databricks_token: Optional[str] = None,
) -> str:
  """Generate a concise title for a conversation based on the first message.

  Args:
      message: The user's first message in the conversation
      max_length: Maximum length of the generated title
      databricks_host: Optional Databricks workspace URL for FMAPI auth
      databricks_token: Optional user's Databricks token for FMAPI auth

  Returns:
      A short, descriptive title (or truncated message as fallback)
  """
  # Fallback: truncate message
  fallback = message[:max_length].strip()
  if len(message) > max_length:
    fallback = fallback.rsplit(' ', 1)[0] + '...'

  try:
    client = _create_client(databricks_host, databricks_token)
    model = _get_model()

    response = await asyncio.wait_for(
      client.chat.completions.create(
        model=model,
        max_tokens=50,
        messages=[
          {
            'role': 'user',
            'content': f'''Generate a very short title (3-6 words max) for this chat message.
The title should capture the main intent/topic. No quotes, no punctuation at the end.

Message: {message[:500]}

Title:''',
          }
        ],
      ),
      timeout=5.0,  # 5 second timeout
    )

    # Extract title from response
    title = response.choices[0].message.content.strip()

    # Clean up: remove quotes, limit length
    title = title.strip('"\'')
    if len(title) > max_length:
      title = title[:max_length].rsplit(' ', 1)[0] + '...'

    return title if title else fallback

  except asyncio.TimeoutError:
    logger.warning('Title generation timed out, using fallback')
    return fallback
  except Exception as e:
    logger.warning(f'Title generation failed: {e}, using fallback')
    return fallback


async def generate_title_async(
  message: str,
  conversation_id: str,
  user_email: str,
  project_id: str,
  databricks_host: Optional[str] = None,
  databricks_token: Optional[str] = None,
) -> None:
  """Generate a title and update the conversation in the background.

  This runs in a fire-and-forget pattern so it doesn't block the main response.

  Args:
      message: The user's first message
      conversation_id: ID of the conversation to update
      user_email: User's email for storage access
      project_id: Project ID for storage access
      databricks_host: Optional Databricks workspace URL for FMAPI auth
      databricks_token: Optional user's Databricks token for FMAPI auth
  """
  try:
    title = await generate_title(
      message,
      databricks_host=databricks_host,
      databricks_token=databricks_token,
    )

    # Update the conversation title
    from .storage import ConversationStorage

    storage = ConversationStorage(user_email, project_id)
    await storage.update_title(conversation_id, title)
    logger.info(f'Updated conversation {conversation_id} title to: {title}')

  except Exception as e:
    logger.warning(f'Failed to update conversation title: {e}')
